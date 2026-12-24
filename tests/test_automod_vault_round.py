"""The vault route: validate → commit only these paths → revert on failure.

The vault is a live, shared, always-dirty tree with no worktree, so "nothing
lands unverified" has to be enforced after the edit, not before it.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

#: The untouched `time.time`, captured before any test patches the module attribute.
_REAL_TIME = time.time

#: The line every numbered task body opens with (#3658). Imported rather than retyped:
#: a fixture that pasted a stale copy would have the body rail refuse the write for a
#: reason the node is not about, which is exactly how this file's 40-odd task lands
#: behaved on the rail's first run.
from agent_mcp._shared import TASK_BODY_CONTRACT as CONTRACT

#: The scratch vault's seeded task file, in one place because three nodes pin its exact
#: bytes as the state a refused land must revert TO. It carries the contract line because
#: every real numbered task file does (#3658): both task writers stamp it through
#: `with_body_contract`, and all 48 graded files in `~/obsidian/autonomy` have it. Without
#: it the body rail refuses the land before the rule any of these nodes is about runs.
SEED_TASK_TEXT = f"---\nid: 1\nstatus: up_next\n---\n\n{CONTRACT}\n\n# task\n"

from agent_mcp.skills import _QUARANTINE_STATUSES
from app.harness.policy import SCHEDULE_STATE_FIELDS
from scripts.automod import state as S, vault_guards as VG, vault_round as V


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _scratch_vault(tmp_path, monkeypatch, *, mock_loaders: bool):
    """A git-init'd vault with one task, one skill, one backlog item.

    `mock_loaders=False` leaves the lander's REAL loader subprocess in place.
    Every fixture in this module until #777 mocked it, which is exactly how the
    skills predicate inside that subprocess could invent the slug `.archived`
    out of a dot-directory and refuse every archive rename while the suite
    stayed green — the refusal lives on the other side of a process boundary,
    so a mocked seam pinned everything except the one line that mattered.
    """
    r = tmp_path / "obsidian"
    (r / "autonomy").mkdir(parents=True)
    (r / "skills" / "foo").mkdir(parents=True)
    (r / "backlog").mkdir()
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com"); git(r, "config", "user.name", "t")
    # The body opens with the contract line because every real numbered task file does:
    # both task writers stamp it through `with_body_contract`, and all 48 graded files in
    # `~/obsidian/autonomy` carry it. A fixture without it is refused by #3658's body rail
    # before the rule the node is about is ever reached.
    (r / "autonomy" / "1-task.md").write_text(SEED_TASK_TEXT)
    (r / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo\n")
    (r / "backlog" / "9-item.md").write_text("---\nstatus: draft\n---\n# item\n")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "base")
    monkeypatch.setattr(V, "VAULT", r)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    if mock_loaders:
        monkeypatch.setattr(V, "loader_errors", lambda paths: [])
    # The skill authoring contract (2026-11-09) is its own question, pinned in
    # tests/test_vault_round_skill_gate.py; fixture runbooks here are new files
    # carrying a live skill's (long) description, which it would rightly refuse.
    monkeypatch.setattr(V, "SKILL_CONTRACT_ENFORCE", False)
    return r


@pytest.fixture
def vault(tmp_path, monkeypatch):
    return _scratch_vault(tmp_path, monkeypatch, mock_loaders=True)


@pytest.fixture
def livevalidatorvault(tmp_path, monkeypatch):
    """Same tree, real loader subprocess: the seam `automod_vault_land` uses."""
    return _scratch_vault(tmp_path, monkeypatch, mock_loaders=False)


def _events(kind):
    return [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == kind]


def test_the_apps_own_config_is_denied(vault):
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "app.json").write_text("{}")
    with pytest.raises(V.VaultRoundError, match="denied"):
        V.land([".obsidian/app.json"], "touch app config")
    assert (vault / ".obsidian" / "app.json").exists(), "a scope refusal does not revert anything"


def test_broken_front_matter_is_refused_and_the_file_put_back(vault):
    f = vault / "autonomy" / "1-task.md"
    f.write_text("---\nid: [unclosed\n---\n# task\n")
    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land(["autonomy/1-task.md"], "break a task", item_id=1)
    assert f.read_text() == SEED_TASK_TEXT
    ev = _events("vault_land")[-1]
    assert ev["ok"] is False and ev["reverted"] == ["autonomy/1-task.md"] and ev["item_id"] == 1


def test_a_new_file_that_fails_validation_is_deleted(vault):
    f = vault / "autonomy" / "2-new.md"
    f.write_text("---\nnot: [valid\n---\n")
    with pytest.raises(V.VaultRoundError):
        V.land(["autonomy/2-new.md"], "add a broken task")
    assert not f.exists()


def test_success_commits_exactly_the_given_paths_and_leaves_the_rest_dirty(vault):
    (vault / "backlog" / "9-item.md").write_text("---\nstatus: up_next\n---\n# item\n")
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo, edited elsewhere\n")
    out = V.land(["backlog/9-item.md"], "backlog: promote #9", item_id=9)
    assert out["ok"] and out["paths"] == ["backlog/9-item.md"]
    shown = git(vault, "show", "--stat", "--format=", out["commit"]).stdout
    assert "backlog/9-item.md" in shown and "SKILL.md" not in shown
    assert "skills/foo/SKILL.md" in git(vault, "status", "--short").stdout, "someone else's edit stays theirs"
    ev = _events("vault_land")[-1]
    assert ev["ok"] and ev["commit"] == out["commit"] and ev["item_id"] == 9


def test_loaders_run_only_for_paths_that_feed_a_prompt_or_the_scheduler(vault, monkeypatch):
    seen = []
    monkeypatch.setattr(V, "loader_errors", lambda paths: seen.append(list(paths)) or [])
    (vault / "backlog" / "9-item.md").write_text("---\nstatus: done\n---\n# item\n")
    V.land(["backlog/9-item.md"], "close #9")
    assert seen == [], "a backlog edit cannot break a prompt; do not spend a loader on it"
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v2\n")
    V.land(["skills/foo/SKILL.md"], "skill: foo v2")
    assert seen == [["skills/foo/SKILL.md"]]


def test_a_loader_failure_reverts_too(vault, monkeypatch):
    monkeypatch.setattr(V, "loader_errors", lambda paths: ["skills/foo: does not load"])
    f = vault / "skills" / "foo" / "SKILL.md"
    f.write_text("---\nname: foo\n---\n# broken in a way only the loader sees\n")
    with pytest.raises(V.VaultRoundError, match="does not load"):
        V.land(["skills/foo/SKILL.md"], "skill: foo")
    assert f.read_text() == "---\nname: foo\n---\n# foo\n"


def test_revert_is_a_plain_git_revert_and_is_recorded(vault):
    (vault / "backlog" / "9-item.md").write_text("---\nstatus: done\n---\n# item\n")
    sha = V.land(["backlog/9-item.md"], "close #9")["commit"]
    out = V.revert(sha, reason="wrong item")
    assert out["reverted"] == sha and out["commit"] != sha
    assert (vault / "backlog" / "9-item.md").read_text() == "---\nstatus: draft\n---\n# item\n"
    assert _events("vault_revert")[-1]["reason"] == "wrong item"


def test_commits_land_on_main_even_from_a_stranded_branch(vault):
    git(vault, "checkout", "-q", "-b", "experiment-7")
    (vault / "backlog" / "9-item.md").write_text("---\nstatus: done\n---\n# item\n")
    V.land(["backlog/9-item.md"], "close #9")
    assert git(vault, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def test_nothing_to_commit_is_an_error_not_a_silent_success(vault):
    with pytest.raises(V.VaultRoundError, match="nothing to commit"):
        V.land(["backlog/9-item.md"], "no-op")


# ── #2175: a refusal that says WHO ALREADY TOOK THE FILE, and leaves a row ───
#
# A concurrent job's pre-flight snapshot (`vault-commit.sh` with no pathspec, its
# documented whole-tree mode) commits whatever is dirty at its instant, including
# another job's in-flight file, under the OTHER job's --author and Job: trailer. The
# author's own `automod_vault_land` then said only "nothing to commit on those paths"
# — true of the index, silent about the sha, and it wrote no ledger row at all, so of
# the 390 `vault_land` rows in promotions.jsonl none records a refusal of this kind.
# The fix is a pointer, not a claim about which of the two readings applies.

def _sweep_commit(vault, rel: str, text: str, author: str) -> str:
    """Simulate the sweep: a second job's commit takes this job's in-flight file."""
    (vault / rel).write_text(text)
    git(vault, "add", "-A", "--", rel)
    git(vault, "commit", "-q", "--author", author, "-m",
        "autonomy-data-pipeline: pre-flight 2026-10-04 (unattributed dirty state)")
    return git(vault, "rev-parse", "HEAD").stdout.strip()


def test_the_refusal_names_the_commit_that_took_the_path(vault):
    """Clause 1, in the shape the item was filed for: the job writes a skill, a
    concurrent snapshot commits it, and the job's own land must answer with a sha a
    reader can go and read, not with a bare "nothing to commit"."""
    rel = "skills/runtime-store-schema-probe/SKILL.md"
    (vault / "skills" / "runtime-store-schema-probe").mkdir(parents=True)
    (vault / rel).write_text("---\nname: runtime-store-schema-probe\n---\n# probe\n")
    swept = _sweep_commit(vault, rel, "---\nname: runtime-store-schema-probe\n---\n"
                                   "# probe\n",
                          "lloyd-autonomy-data-pipeline <adb@jobs.lloyd.local>")
    with pytest.raises(V.VaultRoundError) as got:
        V.land([rel], "consolidation: runtime-store-schema-probe")
    text = str(got.value)
    short = swept[:7]
    assert short in text, (short, text)
    assert rel in text, text
    # The named sha is the commit that last committed THIS path, from the same
    # command the docstring names — not the vault's first commit, not HEAD by luck.
    assert git(vault, "log", "-1", "--format=%h", "--", rel).stdout.strip() == short
    assert git(vault, "cat-file", "-e", swept).returncode == 0
    # And the sentence says what the sha IS without asserting which reading applies:
    # either somebody else's snapshot took this job's content, or there was no change.
    assert "a commit not its own took it" in text, text
    assert "unattributed dirty state" in text, text


def test_the_refusal_names_each_path_with_its_own_commit(vault):
    """Two named paths, two different taking commits: the answer pairs them, so a
    reader can tell which file went into which sweep."""
    git(vault, "add", "-A", "--", "backlog/9-item.md")
    git(vault, "commit", "-q", "--author", "job-a <a@jobs.lloyd.local>",
        "-m", "job a took the item")
    idx = "memory/learnings/skills-index.md"
    (vault / "memory" / "learnings").mkdir(parents=True, exist_ok=True)
    (vault / idx).write_text("# index\n")
    item_sha = git(vault, "log", "-1", "--format=%h", "--", "backlog/9-item.md").stdout.strip()
    _sweep_commit(vault, idx, "# index\n", "job b <b@jobs.lloyd.local>")
    idx_sha = git(vault, "log", "-1", "--format=%h", "--", idx).stdout.strip()
    with pytest.raises(V.VaultRoundError) as got:
        V.land(["backlog/9-item.md", idx], "two paths")
    text = str(got.value)
    assert f"backlog/9-item.md -> {item_sha}" in text, text
    assert f"{idx} -> {idx_sha}" in text, text


def test_the_refusal_still_carries_the_head_substring_the_promoter_matches(vault):
    """Clause 1's other half: the phrases below are additions. `promote.py` classifies
    a repeated rollback as `no_change` by `"nothing to commit" in str(exc)`, so the
    extended text has to still open with what it matched before."""
    rel = "skills/foo/SKILL.md"
    swept = _sweep_commit(vault, rel, "---\nname: foo\n---\n# foo changed\n",
                          "lloyd-autonomy-data-pipeline <adb@jobs.lloyd.local>")
    with pytest.raises(V.VaultRoundError, match="nothing to commit") as got:
        V.land([rel], "no-op again")
    assert str(got.value).startswith(V.NOTHING_TO_COMMIT), str(got.value)
    assert swept[:7] in str(got.value)


def test_a_refused_land_writes_exactly_one_ok_false_row_with_the_shas(vault):
    """Clause 3: every other refusal on this path already wrote a row; this one wrote
    nothing. Now the ledger can answer "did a land commit nothing today, and what took
    its content?" without the caller's run record."""
    before = len(_events("vault_land"))
    rel = "memory/learnings/skills-usage.jsonl"
    (vault / "memory" / "learnings").mkdir(parents=True, exist_ok=True)
    (vault / rel).write_text('{"skill": "x"}\n')
    swept = _sweep_commit(vault, rel, '{"skill": "x"}\n',
                          "lloyd-autonomy-data-pipeline <adb@jobs.lloyd.local>")
    with pytest.raises(V.VaultRoundError):
        V.land([rel], "usage row", session_id="sess-83")
    rows = _events("vault_land")
    assert len(rows) == before + 1, f"wrote {len(rows) - before} rows, expected exactly one"
    row = rows[-1]
    assert row["ok"] is False, row
    assert row["paths"] == [rel], row
    assert "nothing to commit on those paths" in row["errors"][0], row
    short = git(vault, "log", "-1", "--format=%h", "--", rel).stdout.strip()
    assert row["held_by"] == {rel: short}, row
    assert short in row["errors"][0], row
    assert row["session_id"] == "sess-83", row
    # A land that made no commit must not appear to have made one: the passing row's
    # `commit` key is absent here, so no reader mistakes the sweep's sha for this land.
    assert "commit" not in row, row
    # The row points at a commit whose author is the OTHER job — which is the whole
    # defect this refusal now makes legible from the ledger alone.
    assert git(vault, "log", "-1", "--format=%an", swept).stdout.strip() == \
        "lloyd-autonomy-data-pipeline", row


def test_a_path_with_no_commit_in_history_is_named_without_a_sha(vault):
    """Clause 4: git has never seen this path, so there is no sha to name and none is
    invented. The call still refuses — an unlandable path is not a success."""
    ghost = "backlog/never-committed-item.md"
    with pytest.raises(V.VaultRoundError) as got:
        V.land([ghost], "land a path git has never seen")
    text = str(got.value)
    assert text.startswith(V.NOTHING_TO_COMMIT), text
    assert ghost in text, text
    assert "none of them has a commit in HEAD's history" in text, text
    # No fabricated pointer: every hex token of sha length in the message must be a
    # real object in this repo. An empty answer names none, and none may appear.
    for tok in _hex_tokens(text):
        assert git(vault, "cat-file", "-e", tok).returncode == 0, tok


def test_a_never_held_path_still_refuses_with_an_empty_held_by_and_no_commit(vault):
    """#3186 clause 4: the refusal the consumer-side rescue must never reach.

    `held_by_head_landing` reads a refusal's `held_by` as the proof that HEAD holds
    the round's bytes, so the not-held case has to stay an empty map naming no sha
    and carrying no `commit` key — a path git has never committed is nothing to be
    rescued onto, and this item's own fix depends on that staying a refusal. The
    text still opens with `NOTHING_TO_COMMIT`, which is the substring
    `scripts/autoresearch/promote.py` matches to classify a repeated undo."""
    ghost = "backlog/never-committed-item.md"
    before = len(_events("vault_land"))
    with pytest.raises(V.VaultRoundError, match="nothing to commit") as got:
        V.land([ghost], "land a path git has never seen", session_id="sess-3186")
    text = str(got.value)
    assert text.startswith(V.NOTHING_TO_COMMIT), text
    assert "nothing to commit" in text, "promote.py's undo classifier keys on this"
    rows = _events("vault_land")
    assert len(rows) == before + 1, f"wrote {len(rows) - before} rows, expected one"
    row = rows[-1]
    assert row["ok"] is False and row["session_id"] == "sess-3186", row
    assert row["paths"] == [ghost], row
    assert row["held_by"] == {}, "no sha to rescue onto: the map stays empty"
    assert "commit" not in row, row
    # git's own answer, not the code's: no commit anywhere in HEAD's history.
    assert git(vault, "log", "--format=%h", "--", ghost).stdout.strip() == ""


def test_a_git_error_is_absence_and_never_a_guess(vault, monkeypatch):
    """The one survivor of a mutant sweep: swap the lookup's `continue` for a placeholder
    and every other node stays green, because on a real tree `_git` never raises. So the
    docstring's claim that a git error is absence too is graded here — git answers a
    `log` query with an exception, and the refusal must name NO sha for that path, name
    the path in its no-sha set, and still refuse."""
    rel = "backlog/9-item.md"
    real = V._git

    def die_on_log(*args):
        if args and args[0] == "log":
            raise RuntimeError("git: unable to read commit graph")
        return real(*args)

    monkeypatch.setattr(V, "_git", die_on_log)
    with pytest.raises(V.VaultRoundError) as got:
        V.land([rel], "lookup cannot run")
    text = str(got.value)
    assert text.startswith(V.NOTHING_TO_COMMIT), text
    assert not _hex_tokens(text), f"a sha was named from a failed lookup: {text}"
    assert f"{rel} -> (none)" not in text, text
    assert "none of them has a commit in HEAD's history" in text, text
    assert _events("vault_land")[-1]["held_by"] == {}, _events("vault_land")[-1]


# ── #2175 clause 5: the bytes behind "the ledger has no refusal of this kind" ──
#
# The report this item quotes — every `vault_land` row of 2026-10-04 is `ok: true`, so
# task-83's three refusals are nowhere in the ledger — was read out of the LIVE ledger,
# which another job appends to between one reading and the next. #2042's own finding is
# why a dated copy sits in `backlog/data/`: the live file is not a witness. This extract
# is every `vault_land` row dated 2026-10-04 whose `created_at` is at or before
# 08:31:40Z — twelve rows, copied out byte for byte at 10:50Z.
#
# The path is dated (#2178). #2175's clause 5 named `backlog/data/promotions.jsonl`, which
# is the path the retention sweep retired: #2054's para records that "the promotions ledger
# is no longer mirrored into the vault", and #2064 deleted the 33,113,707-byte copy at
# vault `ffc04ce5`. `tests/test_failure_ledger_witness.py` fails its first node while ANY
# file stands on that path, so the land that followed clause 5 literally is what left main
# red at `4e6bae21` — the witness and the retire were written by two items that never read
# each other. Same twelve bytes, at a name in the shape every other witness in that
# directory has, and no retired path touched.

WITNESS_2175_VAULT_PATH = "backlog/data/2026-10-04.2175-vault-land-witness.jsonl"


@pytest.mark.live_vault
def test_the_vault_copy_shows_a_day_of_lands_with_no_refusal_of_this_kind():
    """Re-derived from committed bytes, not from a live file that keeps growing.

    `wc -l < backlog/data/2026-10-04.2175-vault-land-witness.jsonl` is 12 — the figure
    this item's triage quotes — and it is the twelve `vault_land` rows the live ledger held
    for 2026-10-04
    up to 08:31:40Z, when that count was taken. Every one is `ok: true` and none carries
    a `held_by` key, which is the whole report in bytes: three task-83 lands refused with
    "nothing to commit on those paths" and not one of them is in the ledger.

    The cut at 08:31:40Z is the count's own timestamp, not a filter that flatters the
    claim: the live file has gained three more rows since (items 2172, 2177, 2176, all
    `ok: true`), and a copy that grew with it would stop being the twelve the triage
    counted. What this extract is evidence of is the ABSENCE of an `ok: false` row, and
    the node asserts exactly that, so the next reader re-derives the finding rather than
    trusting a line count that a landing job moves every few minutes.

    Read from disk if it is there, else from the last commit that touched the path: the
    sweep this item describes deletes vault files and commits the deletion, and a check
    that skipped once the file vanished would be a witness the defect could silence.
    """
    import json
    text = _witness_2175_bytes()
    if text is None:
        pytest.skip(f"{WITNESS_2175_VAULT_PATH} is neither on disk nor in the vault's "
                    "history, so the copy is unreadable here")
    rows = [json.loads(l) for l in text.splitlines() if l.strip()]
    assert len(text.splitlines()) == 12, "the file's line count is what wc -l reports"
    assert len(rows) == 12, f"the extract holds {len(rows)} rows, not the 12 triage counted"
    assert all(r.get("event") == "vault_land" for r in rows), "not the extract asked for"
    dates = [str(r.get("created_at", "")) for r in rows]
    assert all(d.startswith("2026-10-04") for d in dates), dates[0]
    assert min(dates) == "2026-10-04T00:51:17Z" and max(dates) == "2026-10-04T08:31:40Z", \
        "the extract is not the twelve rows up to the count's own timestamp"
    assert all(r.get("ok") is True for r in rows), \
        "a refusal is in the extract, so it no longer shows a day with none"
    assert not [r for r in rows if "held_by" in r], \
        "the extract postdates #2175 and cannot show the pre-fix absence"


def _witness_2175_bytes() -> str | None:
    """The committed extract, from disk or from the last sha that wrote the path."""
    rel = WITNESS_2175_VAULT_PATH
    root = V.VAULT
    if not (root / ".git").exists():
        return None
    disk = root / rel
    if disk.is_file():
        return disk.read_text(encoding="utf-8", errors="replace")
    seen = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%H",
                           "--", rel], capture_output=True, text=True, check=False)
    sha = (seen.stdout or "").strip()
    if seen.returncode != 0 or not sha:
        return None
    got = subprocess.run(["git", "-C", str(root), "show", f"{sha}:{rel}"],
                         capture_output=True, text=True, check=False)
    return None if got.returncode != 0 else got.stdout



def test_a_mixed_batch_names_the_sha_it_has_and_none_for_the_path_it_lacks(vault):
    """The same rule inside a batch: one path HEAD holds (named with its sha), one git
    never committed (named with nothing after it), and the no-sha set is stated."""
    git(vault, "add", "-A", "--", "backlog/9-item.md")
    git(vault, "commit", "-q", "--author", "job-a <a@jobs.lloyd.local>",
        "-m", "job a took the item")
    item_sha = git(vault, "log", "-1", "--format=%h", "--", "backlog/9-item.md").stdout.strip()
    (vault / "memory" / "learnings").mkdir(parents=True, exist_ok=True)
    ghost = "memory/learnings/never-indexed.md"
    with pytest.raises(V.VaultRoundError) as got:
        V.land(["backlog/9-item.md", ghost], "mixed batch")
    text = str(got.value)
    assert f"backlog/9-item.md -> {item_sha}" in text, text
    assert f"{ghost} -> (none)" in text, text
    assert "With no commit named for it, and none invented" in text, text
    for tok in _hex_tokens(text):
        assert git(vault, "cat-file", "-e", tok).returncode == 0, tok

def _hex_tokens(text: str) -> list[str]:
    """Every run of 7+ hex characters in a refusal — the shape a named sha has, so the
    no-fabrication check has something to check."""
    import re
    return [t for t in re.findall(r"\b[0-9a-f]{7,40}\b", text)]



# ── #955: the landing clause, and what an abstention leaves behind ──────────


def write_item(d: Path, item_id: int, clauses: list[str]) -> Path:
    """An item in the backlog tree with front-matter acceptance clauses — what
    `review.item_contract` reads. Empty `clauses` means the file has none."""
    import yaml
    body = ("---\nstatus: up_next\nboard: lloyd\nacceptance_clauses:\n"
            f"{yaml.dump(list(clauses), default_flow_style=False, indent=2)}"
            "---\n\n# A thing\n\nDo it.\n") if clauses else (
        "---\nstatus: up_next\nboard: lloyd\n---\n\n# A thing\n\nDo it.\n")
    p = d / f"{item_id}-a-thing.md"
    p.write_text(body, encoding="utf-8")
    return p


@pytest.fixture
def items(tmp_path, monkeypatch):
    """A backlog tree of one, so `item_contract` is readable without the vault."""
    import scripts.automod.backlog as B
    d = tmp_path / "backlog-items"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    return d


GRADER_SAYS_CONTENT_MET_LANDING_UNMET = {
    "premise": "sound", "summary": "content is fine, no commit yet", "test_honesty": [],
    "seams_unverified": [],
    "clauses": [
        {"clause": 1, "verdict": "met", "evidence_path": "skills/foo/SKILL.md",
         "evidence_line": 1, "test_node_id": "", "how_verified": "read", "note": "named"},
        {"clause": 2, "verdict": "unmet", "evidence_path": "", "evidence_line": 0,
         "test_node_id": "", "how_verified": "read",
         "note": "Never landed — uncommitted working-tree state, no revertable sha."},
    ]}


def test_a_vault_round_whose_contract_demands_a_sha_can_reach_a_commit(vault, items, monkeypatch):
    """#425 and #502, end to end. The item's clause 2 IS the landing; `land()`
    grades before it commits, so the reviewer reported "no revertable sha" and
    refused — twice on each item, clause 1 satisfied both times — and the second
    refusal reverted the work. Only the network seam is replaced: the grader is
    the real `review.grade_vault`, as on the MCP path."""
    import scripts.automod.backlog as B
    import scripts.automod.review as RV
    write_item(items, 42, ["the skill names the retry rule",
                           "The change lands via automod_vault_land as one revertable sha on vault main"])
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": True, "structured": GRADER_SAYS_CONTENT_MET_LANDING_UNMET})
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo names the retry rule (#42)", item_id=42)
    assert out["review"] == "pass", "a clause about the landing must not refuse the round"
    sha = out["commit"]
    assert out["landing_clauses"] == [{"clause": 2, "verdict": "met", "commit": sha}]
    ev = _events("vault_land")[-1]
    assert ev["landing_clauses"] == out["landing_clauses"]
    # A land the reviewer passed carries no skip reason: `review: pass` beside a
    # reason naming a reviewer that was never consulted would be a false field.
    assert out["review_reason"] is None and ev["review_reason"] is None
    assert [c["clause"] for c in ev["review_clauses"]] == [1, 2]
    assert ev["review_clauses"][1]["commit"] == sha
    # The consumer that closes a vault item on its review: with clause 2 graded
    # from the sha the contract is complete; before #955 it stayed
    # `post_landing` forever and this answered None, which left the item open.
    outcome = B.vault_review_outcome(S.LEDGER_PATH, [sha])
    assert outcome and outcome["acceptance"] == "met", outcome
    assert sorted(c["clause"] for c in outcome["clause_outcomes"]) == [1, 2]


def test_a_landing_clause_is_the_only_clause_graded_after_the_commit(vault, items, monkeypatch):
    """The indices come from the contract, so the caller can grade them even when
    the grader abstained and returned no rows at all."""
    write_item(items, 43, ["the skill names the retry rule",
                           "The change is submitted through `automod_vault_land` as one call "
                           "naming exactly the six SKILL.md paths above, and no path under "
                           "~/lloyd changes.",
                           "No field list names `board_id` (0 occurrences across 37 real keys)."])
    assert V._landing_clause_indices(43) == [2]
    # The reviewer grades 1 and 3, marks 2 `post_landing` for the caller, and says
    # nothing that would refuse the round; `land()` then fills 2 in from the sha.
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "all content clauses met",
        [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "post_landing",
          "subject": "landing"}, {"clause": 3, "verdict": "met"}]))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo (#43)", item_id=43)
    assert out["landing_clauses"] == [{"clause": 2, "verdict": "met", "commit": out["commit"]}]
    # Clauses 1 and 3 stay the reviewer's: the exclusion must not widen until it
    # swallows the whole contract. Clause 2's `post_landing` placeholder is gone,
    # replaced by the verdict the sha carries.
    recorded = _events("vault_land")[-1]["review_clauses"]
    assert [(c["clause"], c["verdict"]) for c in recorded] == [(1, "met"), (2, "met"), (3, "met")]
    assert "commit" not in recorded[0] and recorded[1]["commit"] == out["commit"]
    # A land the reviewer passed is not explained by a reviewer that was never
    # consulted: the reason field is a skip's, and a passing land has none.
    assert out["review_reason"] is None
    assert _events("vault_land")[-1]["review_reason"] is None


def test_a_landing_clause_is_graded_unmet_when_a_named_path_missed_the_commit(vault, items, monkeypatch):
    """The after-the-fact verdict is derived from the commit's own file list, not
    asserted. Here the round named two paths and only one was changed, so the sha
    does not contain the other and the clause that names both is false — recorded
    as false rather than as a pass that `git show` contradicts."""
    (vault / "skills" / "foo" / "SECOND.md").write_text("---\nname: second\n---\n# second\n")
    git(vault, "add", "-A", "--", "skills/foo/SECOND.md")
    git(vault, "commit", "-q", "-m", "second file exists and will not change")
    write_item(items, 44, ["The change lands through automod_vault_land naming exactly "
                           "skills/foo/SKILL.md and skills/foo/SECOND.md"])
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("pass", "content met"))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    out = V.land(["skills/foo/SKILL.md", "skills/foo/SECOND.md"], "skill: foo (#44)", item_id=44)
    row = out["landing_clauses"][0]
    assert row["verdict"] == "unmet" and row["commit"] == out["commit"]
    assert "skills/foo/SECOND.md" in row["note"]
    assert _events("vault_land")[-1]["landing_clauses"] == out["landing_clauses"]


async def test_the_landing_fields_survive_the_mcp_tool_boundary(vault, items, monkeypatch):
    """The one process boundary this change crosses.

    `agent_mcp/automod.py` is the ONLY caller that wires a grader — it sets
    `VR.GRADER = RV.grade_vault` itself and hands the agent `json.dumps(out)` —
    so it is where `landing_clauses` and `review_reason` are either kept or
    dropped on the floor. A test on the in-process `land()` return value cannot
    see that. Only the network seam is replaced, so the handler runs the real
    `grade_vault` over the real contract. The IV gate is stubbed: it reads
    session state, and what is under test here is the payload, not who may call.
    """
    import json

    import agent_mcp.automod as AM
    import scripts.automod.review as RV
    monkeypatch.setattr(AM, "_inner_voice_gate", lambda action: None)
    write_item(items, 45, ["the skill names the retry rule",
                           "The change lands through automod_vault_land as one "
                           "revertable sha on vault main"])
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": True, "structured": GRADER_SAYS_CONTENT_MET_LANDING_UNMET})
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    payload = json.loads((await AM.call_tool("automod_vault_land", {
        "paths": ["skills/foo/SKILL.md"], "message": "skill: foo names the retry rule (#45)",
        "item_id": 45})).content[0].text)
    # The reviewer said clause 2 was unmet because no sha existed; the handler
    # still reports a pass, and clause 2's real verdict comes back from the commit.
    assert payload["review"] == "pass" and payload["commit"]
    assert payload["landing_clauses"] == [{"clause": 2, "verdict": "met",
                                           "commit": payload["commit"]}]
    assert payload["review_reason"] is None


def test_a_skipped_vault_review_records_which_abstention_it_was(vault, items, monkeypatch):
    """All six skip causes, verbatim. #955's merged finding: 34 of 54 successful
    item-bound landings carried one unlabelled word, so a refusal a later attempt
    ignored was indistinguishable from a grader outage."""
    import scripts.automod.review as RV
    write_item(items, 90, ["a clause"])
    write_item(items, 91, [])
    reasons = []
    monkeypatch.setattr(V, "GRADER", None)
    reasons.append(V._vault_review(["a.md"], 1)[1])
    monkeypatch.setattr(V, "GRADER", lambda **kw: (_ for _ in ()).throw(RuntimeError("engine gone")))
    reasons.append(V._vault_review(["a.md"], 1)[1])
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": "backend 503"})
    reasons.append(RV.grade_vault(item_id=90, paths=["a.md"], diff="+x", vault=vault)[1])
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": True, "structured": {"premise": "?"}})
    reasons.append(RV.grade_vault(item_id=90, paths=["a.md"], diff="+x", vault=vault)[1])
    S.append_event({"event": "backlog_triage", "item_id": 90, "verdict": "confirmed",
                    "surface": "code", "acceptance": "a", "acceptance_clauses": ["the skill version is bumped"]},
                   path=S.LEDGER_PATH)
    reasons.append(RV.grade_vault(item_id=90, paths=["a.md"], diff="+x", vault=vault)[1])
    reasons.append(RV.grade_vault(item_id=91, paths=["a.md"], diff="+x", vault=vault)[1])
    assert len(set(reasons)) == 6, reasons
    assert [r.split(":")[0].split(" not vault")[0] for r in reasons[:4]] == [
        "no grader configured", "grader raised RuntimeError",
        "grader did not answer", "grader returned an unusable object"], reasons
    assert reasons[4].startswith("surface is code, not vault")
    assert "item #91 has no acceptance clauses" == reasons[5]
    # And one of them, carried all the way onto the ledger by a landing.
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", "grader did not answer: 503", []))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v6\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo v6", item_id=9)
    assert out["review"] == "skipped" and out["review_reason"] == "grader did not answer: 503"
    ev = _events("vault_review")[-1]
    assert ev["blocking"] is False and ev["kind"] == "skipped"
    assert ev["review_reason"] == "grader did not answer: 503"
    assert _events("vault_land")[-1]["review_reason"] == "grader did not answer: 503"


def test_a_land_bound_to_no_item_is_not_recorded_as_a_grader_outage(vault):
    """`scripts/autoresearch/promote.py` and this module's CLI never wire a
    grader, so every prompt promotion shared one label with a grader being down."""
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v7\n")
    out = V.land(["skills/foo/SKILL.md"], "autoresearch: promote v-x")
    assert out["review"] == "skipped"
    assert "no item bound" in out["review_reason"]
    assert "autoresearch" in out["review_reason"] and "not consulted" in out["review_reason"]
    assert out["review_reason"] != "grader did not answer: backend 503"
    assert _events("vault_land")[-1]["review_reason"] == out["review_reason"]
    assert _events("vault_review") == [], "there is no item to file a review against"


# ── #4417: a no-change refusal books the review that actually ran ────────────
#
# `land()` grades the contract BEFORE the `git diff --cached --quiet` guard, so on that
# branch the verdict already exists as a function-local (`review` set at
# `scripts/automod/vault_round.py:2094`, `clauses` at `:2091`) — and the refusal row
# threw it away for a hard-coded `"review": "skipped"`. Live witness, item #4270 — its
# triage reads the pair as one call, same `session_id=20261120_015016_autocode_f2c1` and
# the same two paths: `2026-11-20T10:00:25Z vault_review kind=pass blocking=false` with
# five `met` clauses, then `2026-11-20T10:05:28Z vault_land ok=false review='skipped'`
# carrying no `review_clauses` key at all. 46 such pairs sit in `promotions.jsonl`
# since 2026-11-01.
# #4270's own implement round read the land row alone, concluded no verdict was
# obtainable, reported all five clauses `deferred` — and `deferred` is not the exempt
# kind in the #2691/#3186 rescue, so an item whose grader had marked every clause `met`
# was parked in `owed`. #955's rule is the standard this fixes: a skip reason has to be
# true, and a wrong one is worse than an absent one.

#: The contract both halves of the comparison below are graded against. No clause is
#: landing-shaped — `review.LANDING_CLAUSE_RX` matches none of the three — so the only
#: rows either land row can carry are the grader's own.
CLAUSES_4417 = ["the skill names the retry rule",
                "the refusal row carries the grader's own verdict",
                "the ledger row says what the reviewer said"]


def _grader_says_every_clause_met(**kw):
    """The fake reviewer: `pass`, and one `met` row per clause of CLAUSES_4417."""
    return ("pass", "all three content clauses met",
            [{"clause": i, "verdict": "met"} for i in range(1, len(CLAUSES_4417) + 1)])


def test_a_no_change_refusal_after_a_passing_review_books_that_verdict(vault, items, monkeypatch):
    """Clauses 1-3, in the shape the ledger actually shows: the reviewer passed THIS
    call's round, and the refusal that follows it has to say so.

    The bytes are taken the way they are taken live — a concurrent pre-flight snapshot
    commits the job's in-flight skill, so the job's own land stages nothing. The review
    block runs before the guard either way, which is the whole point: the verdict is in
    hand at the moment the row is written.
    """
    write_item(items, 4417, CLAUSES_4417)
    monkeypatch.setattr(V, "GRADER", _grader_says_every_clause_met)
    rel = "skills/foo/SKILL.md"
    swept = _sweep_commit(vault, rel, "---\nname: foo\n---\n# foo retry rule\n",
                          "lloyd-autonomy-data-pipeline <adb@jobs.lloyd.local>")
    with pytest.raises(V.VaultRoundError, match="nothing to commit"):
        V.land([rel], "skill: foo names the retry rule (#4417)", item_id=4417)
    rows = _events("vault_land")
    assert len(rows) == 1, f"the guard writes exactly one row: {rows}"
    row = rows[-1]
    # Clause 1: the verdict the grader gave, not the word for a grader that was never
    # consulted. This is the one field a later reader greps, and it was lying.
    assert row["review"] == "pass", row
    # Clause 2: one row per graded clause, each carrying the grader's verdict.
    assert [c["clause"] for c in row["review_clauses"]] == [1, 2, 3], row
    assert [c["verdict"] for c in row["review_clauses"]] == ["met", "met", "met"], row
    # Clause 3: a pass arrives unexplained. `review_reason` means "why the second
    # reader did not answer" everywhere else in this function, and the no-change
    # sentence explains the LAND — which is `errors[0]'s` job, and stays there.
    assert "review_reason" not in row, row
    assert "nothing to commit on those paths" in row["errors"][0], row
    # Clause 5's content, on the same row: the #2175 shape is untouched by this fix.
    assert row["ok"] is False and row["paths"] == [rel], row
    assert row["held_by"] == {
        rel: git(vault, "log", "-1", "--format=%h", "--", rel).stdout.strip()}, row
    assert "commit" not in row, "a land that made no commit must not appear to have made one"
    # The pass this row contradicted is in the same ledger, from the same call: the
    # pair #4270 shows, and the reason the hard-coded word was a false field.
    review = _events("vault_review")[-1]
    assert (review["item_id"], review["kind"], review["blocking"]) == (4417, "pass", False), review
    assert [c["clause"] for c in review["clauses"]] == [1, 2, 3], review
    assert git(vault, "cat-file", "-e", swept).returncode == 0, "the sweep's sha is real"


def test_a_no_change_refusal_books_the_clause_rows_a_committing_land_would(vault, items,
                                                                          monkeypatch):
    """Clause 2's exact words: THE ROWS THE `ok=true` LAND ROW WOULD HAVE WRITTEN.

    Two calls, one contract text, one fake grader. Item #4418 changes the skill and
    commits it, so its `vault_land` is `ok: true`; item #4417's bytes are taken by a
    sweep first, so it hits the guard. The gradings are identical, so the per-clause
    rows have to agree entry for entry — a refusal is a land that made no commit, not
    a land that was never graded. Neither row can be moved by the landing splice or
    the #2263 shortfall here: no clause of this contract is landing-shaped, and each
    item is graded on its first attempt.
    """
    write_item(items, 4417, CLAUSES_4417)
    write_item(items, 4418, CLAUSES_4417)
    monkeypatch.setattr(V, "GRADER", _grader_says_every_clause_met)
    rel = "skills/foo/SKILL.md"
    _sweep_commit(vault, rel, "---\nname: foo\n---\n# foo retry rule\n",
                  "lloyd-autonomy-data-pipeline <adb@jobs.lloyd.local>")
    with pytest.raises(V.VaultRoundError, match="nothing to commit"):
        V.land([rel], "skill: foo names the retry rule (#4417)", item_id=4417)
    refused = _events("vault_land")[-1]
    (vault / rel).write_text("---\nname: foo\n---\n# foo retry rule, edited again\n")
    V.land([rel], "skill: foo names the retry rule (#4418)", item_id=4418)
    landed = _events("vault_land")[-1]
    assert landed["ok"] is True and landed["review"] == "pass", landed
    assert refused["review"] == landed["review"] == "pass", (refused, landed)
    assert refused["review_clauses"] == landed["review_clauses"], (
        "the refusal must carry the very rows a committing land carries for the same "
        f"grading: {refused.get('review_clauses')} vs {landed.get('review_clauses')}")


def test_an_unbound_no_change_refusal_still_books_the_true_abstention(vault):
    """Clause 4: where `skipped` is the truth, it stays the truth — and its reason
    names the abstention, as #955 ruled, not the land's misfortune.

    An unbound land has no contract to grade, so the reviewer was never consulted;
    that is the sentence this row owes. The no-change explanation is not lost, it just
    moves to where it was always true: `errors[0]`, and the raised message.
    """
    rel = "skills/foo/SKILL.md"
    (vault / rel).write_text("---\nname: foo\n---\n# foo v8\n")
    V.land([rel], "autoresearch: promote v8")
    with pytest.raises(V.VaultRoundError, match="nothing to commit"):
        V.land([rel], "autoresearch: promote v8 again")
    row = _events("vault_land")[-1]
    assert row["ok"] is False and row["item_id"] is None, row
    assert row["review"] == "skipped", row
    assert "no item bound" in row["review_reason"], row
    assert "not consulted" in row["review_reason"], row
    assert "review_clauses" not in row, "nothing was graded, so nothing is claimed"
    assert "nothing to commit on those paths" in row["errors"][0], row


def test_front_matter_checker():
    import tempfile
    d = Path(tempfile.mkdtemp())
    (d / "a.md").write_text("no front matter\n")
    (d / "b.md").write_text("---\nk: v\n---\nbody\n")
    (d / "c.md").write_text("---\nk: v\nbody without close\n")
    (d / "d.md").write_text("---\n- a list\n---\n")
    assert V.frontmatter_error(d / "a.md") is None
    assert V.frontmatter_error(d / "b.md") is None
    assert "never closes" in V.frontmatter_error(d / "c.md")
    assert "mapping" in V.frontmatter_error(d / "d.md")


# ── #777: the land check must be able to express retiring a skill ───────────
#
# `agent_mcp/skills.py:90` skips any dot-prefixed directory, which is what makes
# `skills/.archived/` an archive; `agent_mcp/skills.py` also returns its "do not
# retrieve this" sentinel for a skill whose front matter sets `status: archived`.
# The lander read BOTH as "the skill is broken", so retiring a skill — by moving
# it or by status — was impossible through `automod_vault_land`, and the failed
# validation reverted every other path in the batch with it. Vault commit
# `60776c12` archives `ingest` "by hand because automod_vault_land refuses a move
# into skills/.archived/": the cost of this was a human doing the landing.
#
# These four tests call the real `loader_errors` (and, for the last, the real
# `land`) against `livevalidatorvault`, because both halves of the defect live
# inside the subprocess `loader_errors` spawns — a mocked seam cannot see them.


def _retire_by_rename(vault) -> None:
    """`skills/foo/` → `skills/.archived/foo/`, quarantined at the destination."""
    d = vault / "skills" / ".archived" / "foo"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: foo\nstatus: archived\n---\n# foo retired\n")
    (vault / "skills" / "foo" / "SKILL.md").unlink()


def test_an_archive_directory_is_never_a_skill_slug_to_the_load_check(livevalidatorvault):
    """Clause 1. The path set's only `skills/` entries sit under a dot-directory.

    Before the fix this returned `['skills/.archived: does not load']`: the slug
    was `p.split("/")[1]`, so a two-segment archive path yielded the directory
    name `.archived`, the loader abstained on it — correctly, it is not a skill —
    and the abstention was reported as damage.
    """
    _retire_by_rename(livevalidatorvault)
    errors = V.loader_errors(["skills/foo/SKILL.md", "skills/.archived/foo/SKILL.md"])
    assert not [e for e in errors if ".archived" in e], (
        f"the load check invented a skill slug out of a dot-directory: {errors}")


@pytest.mark.parametrize("status", sorted(_QUARANTINE_STATUSES))
def test_a_quarantine_status_is_not_reported_as_a_broken_skill(livevalidatorvault, status):
    """Clause 2. One test per status in the loader's own set, not a hand-picked one.

    `_QUARANTINE_STATUSES` is imported rather than repeated, so a sixth status
    added to the loader is covered here the same day it is added there; a
    hard-coded list would silently stop covering the set it is meant to pin.
    """
    (livevalidatorvault / "skills" / "foo" / "SKILL.md").write_text(
        f"---\nname: foo\nstatus: {status}\n---\n# foo\n", encoding="utf-8")
    errors = V.loader_errors(["skills/foo/SKILL.md"])
    assert not [e for e in errors if "skills/foo" in e], (
        f"`status: {status}` is a deliberate quarantine — present on disk, pulled "
        f"from retrieval — not a load failure: {errors}")


def test_the_loosened_check_still_refuses_a_skill_directory_with_no_body(livevalidatorvault):
    """Clause 3. Loosening must not empty the check: one call, both verdicts.

    The archived rename from clause 1 and a live `skills/bar/` with no `SKILL.md`
    are judged together, so a fix that made the predicate vacuous would have to
    fail here rather than in the clause-1 test alone.
    """
    _retire_by_rename(livevalidatorvault)
    (livevalidatorvault / "skills" / "bar").mkdir()
    errors = V.loader_errors([
        "skills/foo/SKILL.md", "skills/.archived/foo/SKILL.md", "skills/bar/SKILL.md"])
    assert [e for e in errors if e.startswith("skills/bar:")] == ["skills/bar: no SKILL.md"], (
        f"a live skill directory with no SKILL.md must still be refused: {errors}")
    assert not [e for e in errors if ".archived" in e], errors


def test_a_retirement_by_rename_lands_as_one_commit(livevalidatorvault):
    """Clause 4. `land()`, end to end: one sha, destination present, source gone.

    `loader_errors` unmocked means this exercises the same subprocess the MCP
    tool does — a pass here is `automod_vault_land` accepting a skill retirement,
    which is the acceptance check itself. No `item_id`: the second reader is not
    what is under test, and a land bound to no item is the route the module CLI
    and `scripts/autoresearch/promote.py` take.
    """
    before = int(git(livevalidatorvault, "rev-list", "--count", "HEAD").stdout.strip())
    _retire_by_rename(livevalidatorvault)
    out = V.land(["skills/foo/SKILL.md", "skills/.archived/foo/SKILL.md"],
                 "archive the foo skill")
    assert out["ok"], out
    assert int(git(livevalidatorvault, "rev-list", "--count", "HEAD").stdout.strip()) == before + 1, \
        "the retirement must be one commit, so one revert undoes it"
    assert (livevalidatorvault / "skills" / ".archived" / "foo" / "SKILL.md").is_file()
    assert not (livevalidatorvault / "skills" / "foo" / "SKILL.md").exists()
    shown = git(livevalidatorvault, "show", "--name-only", "--format=", out["commit"]).stdout
    assert {"skills/foo/SKILL.md", "skills/.archived/foo/SKILL.md"} <= set(shown.splitlines()), shown


# ── #1562: the loader child judges the checkout named by `LLOYD_HOME` ────────

def _fake_checkout(root: Path, name: str, *, prompt_len: int, real_layout: bool) -> Path:
    """A directory shaped like a Lloyd checkout for the one import the loader makes.

    Its `app/prompt_builder.py` returns a prompt `prompt_len` characters long: the
    loader's own threshold is 500, so below it is that child's "the system prompt
    failed to build" verdict and above it is its clean verdict.

    `real_layout=True` also writes `app/__init__.py`, which is what makes `app` a
    REGULAR package — the layout every real checkout has. A checkout without it is
    only a PEP 420 namespace portion, and a regular package anywhere on `sys.path`
    beats a namespace portion outright however early the portion sits. That
    asymmetry is the entire defect: the stub checkout the two red tests aim the
    loader at is a bare `app/` directory, while the gate's `PYTHONPATH` names a
    real checkout, so the child answered for the gate's tree, not the one it was
    pointed at.
    """
    checkout = root / name
    (checkout / "app").mkdir(parents=True)
    if real_layout:
        (checkout / "app" / "__init__.py").write_text("", encoding="utf-8")
    (checkout / "app" / "prompt_builder.py").write_text(
        "def build_system_prompt(*a, **k):\n"
        f"    return {'x' * prompt_len!r}\n", encoding="utf-8")
    return checkout


def test_the_loader_subprocess_judges_the_checkout_named_by_loyd_home(
        livevalidatorvault, tmp_path, monkeypatch):
    """Clause: the fresh-interpreter check runs the loaders of `LLOYD_HOME`.

    Both halves run the REAL subprocess (the `livevalidatorvault` fixture leaves it
    unmocked, which is the only way to see what happens across that boundary) and
    aim it at one checkout while the caller's inherited `PYTHONPATH` names the
    other — the shape `scripts/automod/gate.py::_child_env` puts the suite in,
    where `PYTHONPATH` is the round's worktree.

    Half 1 is the one the defect fails: `LLOYD_HOME` is a stub checkout holding a
    prompt builder that cannot clear the 500-character threshold, `PYTHONPATH`
    names a real-layout checkout that can, and the verdict must be the refusal.
    Half 2 points the same two checkouts the other way round, so a loader child
    that refused unconditionally could not pass this test either.
    """
    stub = _fake_checkout(tmp_path, "stub-checkout", prompt_len=20, real_layout=False)
    builds = _fake_checkout(tmp_path, "real-layout-checkout", prompt_len=600, real_layout=True)
    assert not (stub / "app" / "__init__.py").exists() and (builds / "app" / "__init__.py").is_file()

    monkeypatch.setenv("PYTHONPATH", str(builds))
    monkeypatch.setattr(V, "LLOYD_HOME", stub)
    errors = V.loader_errors(["lloyd/SOUL.md"])
    assert [e for e in errors if "failed to build" in e], (
        f"the loader child reported for the checkout on PYTHONPATH ({builds}) instead "
        f"of the one named by LLOYD_HOME ({stub}), whose prompt builder returns 20 "
        f"characters against the loader's 500-character floor: {errors}")

    monkeypatch.setenv("PYTHONPATH", str(stub))
    monkeypatch.setattr(V, "LLOYD_HOME", builds)
    assert V.loader_errors(["lloyd/SOUL.md"]) == [], (
        "LLOYD_HOME holds a builder clearing the 500-character floor, so the verdict "
        "must be clean whatever the caller's PYTHONPATH names")


# ── #1360: an archive staged with `git mv` lands, and is graded as a move ────

ARCHIVE_PATHS = ["skills/foo/SKILL.md", "skills/.archived/foo/SKILL.md"]
LANDING_CLAUSE = ("The change is submitted through `automod_vault_land` as one call "
                  "naming exactly skills/foo/SKILL.md and skills/.archived/foo/SKILL.md.")


def _retire_by_git_mv(vault) -> None:
    (vault / "skills" / ".archived").mkdir(parents=True)
    assert git(vault, "mv", "skills/foo", "skills/.archived/foo").returncode == 0
    (vault / "skills" / ".archived" / "foo" / "SKILL.md").write_text(
        "---\nname: foo\nstatus: archived\n---\n# foo\n")


@pytest.mark.parametrize("shape", ["git_mv", "plain_mv"])
def test_both_archive_shapes_land_as_one_met_commit(livevalidatorvault, items, monkeypatch, shape):
    """Clauses 1, 2 and 4. `git mv` made `git add -A -- <source>` fatal after a
    passing review; plain `mv` survived. Both land now, the reviewer sees a
    rename for the staged shape, and the landing clause derives `met` because
    the source path counts as covered by the rename."""
    vault = livevalidatorvault
    write_item(items, 409, [LANDING_CLAUSE])
    seen = {}

    def _grader(**kw):
        seen["diff"] = kw["diff"]
        return ("pass", "moved", [{"clause": 1, "verdict": "post_landing",
                                   "subject": "landing"}])

    monkeypatch.setattr(V, "GRADER", _grader)
    before = int(git(vault, "rev-list", "--count", "HEAD").stdout.strip())
    (_retire_by_git_mv if shape == "git_mv" else _retire_by_rename)(vault)
    out = V.land(ARCHIVE_PATHS, "archive foo (#409)", item_id=409)
    assert out["ok"], out
    assert int(git(vault, "rev-list", "--count", "HEAD").stdout.strip()) == before + 1
    status = git(vault, "show", "--name-status", "--format=", out["commit"]).stdout
    assert "skills/.archived/foo/SKILL.md" in status, status
    assert git(vault, "cat-file", "-e", f"{out['commit']}:skills/foo/SKILL.md").returncode != 0
    assert not (vault / "skills" / "foo" / "SKILL.md").exists()
    if shape == "git_mv":
        assert "rename from skills/foo/SKILL.md" in seen["diff"], seen["diff"]
        assert "rename to skills/.archived/foo/SKILL.md" in seen["diff"], seen["diff"]
        assert "+++ new file" not in seen["diff"], "a staged destination shown twice"
    assert out["landing_clauses"] == [{"clause": 1, "verdict": "met",
                                       "commit": out["commit"]}]


def test_a_named_path_in_neither_head_nor_the_commit_is_still_unmet(livevalidatorvault, items,
                                                                     monkeypatch):
    """Clause 3. Tolerating a vanished pathspec must not hide a dropped path."""
    vault = livevalidatorvault
    write_item(items, 410, [LANDING_CLAUSE])
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("pass", "moved", []))
    _retire_by_git_mv(vault)
    ghost = "skills/ghost/SKILL.md"
    out = V.land(ARCHIVE_PATHS + [ghost], "archive foo (#410)", item_id=410)
    row = out["landing_clauses"][0]
    assert row["verdict"] == "unmet" and ghost in row["note"], row
    assert "skills/foo/SKILL.md" not in row["note"], "the renamed source is covered"


# Two real gate-role sections with nothing but gate bytes beside them: the gate stack is
# ~100% of the contract, so `check_contract` refuses it on the ceiling. The headings carry
# their trigger text because `check_contract` demands the named tokens live under them —
# a fixture that tripped only the ratio would be a fixture the ratio check could delete.
CONTRACT_HEAVY_SOUL = """---
type: note
---
# Heavy

## ZERO PREAMBLE (never opens with a filler token)
no prose before the first tool call or answer
## BLOCK SIGNAL
the whole response is the block signal with nothing after it
""" + "\n".join(f"- never do this thing number {i}" for i in range(6))


def _contract_errors_in_a_fresh_interpreter(paths, vault_dir):
    """Run the vault route's contract check the way its sibling check is run: a separate
    interpreter, cwd at the repo root, `LLOYD_VAULT` pointing at `vault_dir`."""
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from scripts.automod import vault_round as V\n"
        "print(json.dumps(V.contract_errors(json.loads(sys.argv[1]))))\n"
    )
    import json as _json
    import os
    import sys as _sys
    env = dict(os.environ, LLOYD_VAULT=str(vault_dir))
    return subprocess.run(
        [_sys.executable, "-c", script, _json.dumps(paths), str(vault_dir)],
        cwd=str(V.LLOYD_HOME), capture_output=True, text=True, timeout=180, env=env)


def test_the_contract_refusal_survives_the_vault_routes_fresh_interpreter(vault, monkeypatch):
    """#789 widened `prompt_surface`, and the vault route is the one caller that would
    swallow the widening going wrong.

    The finding this answers said the route runs `check_contract` in a fresh interpreter.
    Half true, and the false half matters: `contract_errors` imports `prompt_surface`
    **in-process** (`vault_round.py:226-232`); the fresh interpreter in this module is
    `loader_errors` (`:199-202`), whose script imports `prompt_builder`, the skills
    loader and the autonomy parser and never reaches `prompt_surface`. So the coverage
    the finding wanted is real but had no existing shape: `contract_errors` is wrapped in
    `try/except Exception` that reports ANY failure as `prompt_surface unavailable`, so
    an import error, a circular import, or a bug in the new `contract_shape`/`rising_run`
    path all arrive as the same generic refusal — and a refusal whose text names the
    wrong cause is the failure mode this loop keeps hitting. Run the route's own function
    in a clean interpreter (nothing imported by pytest, nothing on `sys.path` but the repo
    root, exactly how `loader_errors` spawns one) and require the *ceiling* refusal to come
    back, with the swallow absent and the verdict identical to this process's.
    """
    import json

    # The `vault` fixture mkdirs the trees `check_scope` lets a round write into; the
    # contract's own file lives beside them, so its directory is made here.
    soul = vault / "lloyd" / "SOUL.md"
    soul.parent.mkdir(parents=True, exist_ok=True)
    soul.write_text(CONTRACT_HEAVY_SOUL, encoding="utf-8")

    fresh = _contract_errors_in_a_fresh_interpreter(["lloyd/SOUL.md"], vault)
    assert fresh.returncode == 0, (fresh.stdout[-500:], fresh.stderr[-1500:])
    assert "Traceback" not in fresh.stderr, fresh.stderr[-800:]
    errs = json.loads(fresh.stdout.strip().splitlines()[-1])
    assert any("over the 50% ceiling" in e for e in errs), (
        f"a gate-stack-heavy SOUL.md was not refused across the boundary: {errs}")
    assert not [e for e in errs if "prompt_surface unavailable" in e], (
        f"the widened module failed to import in a clean interpreter and the route "
        f"reported it as the generic swallow: {errs}")

    # Same bytes, same verdict in this process: the two sides must not be running two
    # copies of the arithmetic, which is what made the guardian's two file counts
    # disagree by 2,000 and false-tripped a rollback.
    monkeypatch.setattr(V, "VAULT", vault)
    assert V.contract_errors(["lloyd/SOUL.md"]) == errs

    # The ceiling refusal is a verdict about bytes, not this fixture refusing everything:
    # the same route over a short SOUL.md whose gate stack is ~0 % comes back with a
    # different complaint — the gate-role sections it is missing (`check_contract` also
    # requires every role to survive, and this stub has none). Asserted as the absence of
    # the ceiling refusal rather than an empty list, because writing a fully compliant
    # contract here would be a second copy of the guard suite's `GOOD_CONTRACT`, and a
    # copy that drifts is a control that quietly stops controlling.
    soul.write_text("# Light\n\nBe useful, and say so plainly.\n", encoding="utf-8")
    light = json.loads(_contract_errors_in_a_fresh_interpreter(["lloyd/SOUL.md"], vault)
                       .stdout.strip().splitlines()[-1])
    assert not [e for e in light if "over the 50% ceiling" in e], light


# ── #1868: the vault round's seam decision reads the configured policy ────────
#
# `grade_vault` used to call `decide(parsed, [])`, so `attempt` and `policy`
# fell to their defaults (`1` and `first`) whatever config.yaml said. With the
# shipped `seams_block: never` that refused rounds the operator had ruled a
# seam could never refuse: 4 `vault_review` ledger rows carry the blocking
# spelling after that setting shipped, and #1621's pair (attempt 1 AND attempt
# 2) is the proof both arguments were defaulted, because `seams_block` returns
# False for any policy at attempt 2. These tests run the REAL `grade_vault` with
# only `run_grader` replaced, so the policy has to be read through
# `seams_policy()` → the shared CONFIG, exactly as the code rung reads it.

#: The one grader object these tests need: both clauses met, and the only
#: defect a testable, actionable, never-before-seen seam. The default readings of
#: `parse_review` are what makes it blocking-shaped (#84 in
#: test_review_grader_policy.py pins them), so this is a real grader answer and
#: not a fixture invented to be refused.
GRADER_SAYS_MET_WITH_ONE_SEAM = {
    "premise": "sound", "summary": "content is fine", "test_honesty": [],
    "seams_unverified": [{"seam": "the dashboard reads the ledger the job writes",
                          "testable_before_landing": True,
                          "actionable_in_round": True, "same_as_prior": False}],
    "clauses": [
        {"clause": 1, "verdict": "met", "evidence_path": "skills/foo/SKILL.md",
         "evidence_line": 1, "test_node_id": "", "how_verified": "read", "note": "named"},
    ]}


def _seams_policy_set(monkeypatch, policy: str) -> None:
    """Set `automod.review.seams_block` through the config `seams_policy()` reads,
    not by patching the function: the bug was a caller bypassing that reader, so a
    test that patched the reader could not fail it."""
    from app.config import CONFIG
    automod = dict(CONFIG.get("automod") or {})
    review = dict(automod.get("review") or {})
    review["seams_block"] = policy
    automod["review"] = review
    monkeypatch.setitem(CONFIG, "automod", automod)


def _grade_once(items, monkeypatch, *, attempt: int):
    """One real `grade_vault` over a one-clause item, grader answer fixed."""
    import scripts.automod.review as RV
    write_item(items, 411, ["the skill names the retry rule"])
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": True, "structured": GRADER_SAYS_MET_WITH_ONE_SEAM})
    return RV.grade_vault(item_id=411, paths=["skills/foo/SKILL.md"], diff="x",
                          attempt=attempt)


def test_the_shipped_seams_policy_means_a_vault_round_cannot_refuse_on_a_seam(vault, items,
                                                                              monkeypatch):
    """Clause 1, on the shipped setting: config.yaml says `never`, so a vault
    round whose clauses are met and whose only defect is a testable, actionable
    seam must not be a `retry` — and the seam must still be in the findings, in
    the advisory spelling, because advisory is a report and not a deletion.
    """
    _seams_policy_set(monkeypatch, "never")
    kind, findings, clauses = _grade_once(items, monkeypatch, attempt=1)
    assert kind == "pass", f"`seams_block: never` refused anyway: {kind} — {findings}"
    assert "seam unverified (advisory under seams_block=never)" in findings, findings
    assert "the dashboard reads the ledger the job writes" in findings, findings
    assert [c["verdict"] for c in clauses] == ["met"], clauses


def test_a_vault_round_decides_a_seam_by_the_attempt_it_is_given(vault, items, monkeypatch):
    """Clause 2: `first` blocks attempt 1 and advises on attempt 2, so threading
    is demonstrably real and not a hard-wired `never`. Same grader answer, same
    policy, only the attempt differs — which is the only shape that distinguishes
    `attempt=attempt` from no argument at all."""
    _seams_policy_set(monkeypatch, "first")
    first_kind, first_findings, _ = _grade_once(items, monkeypatch, attempt=1)
    assert first_kind == "retry", first_findings
    assert first_findings.startswith("seam unverified: "), first_findings

    second_kind, second_findings, _ = _grade_once(items, monkeypatch, attempt=2)
    assert second_kind == "pass", (
        f"attempt 2 refused on a policy that permits refusal on attempt 1 only: "
        f"{second_findings}")
    assert "seam unverified (attempt 2, not refusing again)" in second_findings, second_findings


def test_the_round_tells_the_grader_which_attempt_this_is(vault, items, monkeypatch):
    """Clause 3, across the `land()` → `_vault_review` → `GRADER` boundary: the
    attempt count `land()` already computes for the ledger row has to reach the
    grader, or a round graded after one refusal is decided as if it were the
    first. A prior blocking row for the item is what makes this attempt 2, which
    is how the count is produced in production."""
    seen: list[int] = []

    def _grader(**kw):
        seen.append(kw["attempt"])
        # A verdict row for the item's one clause: a `pass` that carried none is a
        # grading that did not exist, and #2263 refuses the land on that at
        # attempt 2 — this test is about the kwarg, so it has to grade.
        return ("pass", "content met, no advisories", [{"clause": 1, "verdict": "met"}])

    monkeypatch.setattr(V, "GRADER", _grader)
    write_item(items, 412, ["the skill names the retry rule"])
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v2\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo v2 (#412)", item_id=412)
    assert out["ok"], out
    assert seen == [1], seen

    S.append_event({"event": "vault_review", "item_id": 412, "kind": "retry",
                    "blocking": True, "attempt": 1, "findings": "seam unverified: x"})
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v3\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo v3 (#412)", item_id=412)
    assert out["ok"], out
    assert seen == [1, 2], (
        f"the second grading was decided as attempt {seen[-1]}; the grader needs the "
        "same count the ledger row would carry")


def test_an_advisory_surviving_a_pass_is_recorded_on_the_landing(vault, items, monkeypatch):
    """Clause 4: making a seam advisory is only a report if the report is kept, in
    both places a reader of this item has. A refused round writes `findings` on its
    own row and then reverts, so a PASSING round's findings had nowhere to go at all
    — they were computed and dropped at the call site. This lands a real
    `grade_vault` pass carrying a real advisory seam and reads it back off the
    `vault_land` event AND off `backlog.vault_review_outcome`, the record that
    closes a vault item: an advisory on an event nobody queries is the same as a
    deleted rail."""
    import scripts.automod.backlog as B
    import scripts.automod.review as RV
    _seams_policy_set(monkeypatch, "never")
    write_item(items, 413, ["the skill names the retry rule"])
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": True, "structured": GRADER_SAYS_MET_WITH_ONE_SEAM})
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo names the retry rule (#413)", item_id=413)
    assert out["ok"] and out["review"] == "pass", out
    assert "seam unverified (advisory under seams_block=never)" in out["review_findings"], out
    ev = _events("vault_land")[-1]
    assert "the dashboard reads the ledger the job writes" in ev["review_findings"], ev
    outcome = B.vault_review_outcome(S.LEDGER_PATH, [out["commit"]])
    assert outcome and outcome["acceptance"] == "met", outcome
    assert "the dashboard reads the ledger the job writes" in outcome["review_findings"], (
        f"the record that closes the item dropped the advisory the review passed: {outcome}")


def test_a_pass_with_nothing_to_report_records_no_findings_field(vault, items, monkeypatch):
    """The positive control for the clause-4 key's absence rule: a pass whose
    findings string is EMPTY — the reviewer said nothing beyond its verdict — gets
    no `review_findings` on the event or on the outcome, so a reader can tell "the
    reviewer had no finding" from "the field was written empty", and the landing
    rows this key predates stay exactly what they were. A pass that DID say
    something writes it verbatim, summary or not: the key is "the reviewer's report
    of a round it passed", not "the advisories only".
    """
    import scripts.automod.backlog as B
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "", [{"clause": 1, "verdict": "met"}]))
    write_item(items, 414, ["the skill names the retry rule"])
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v9\n")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo v9 (#414)", item_id=414)
    assert out["ok"] and "review_findings" not in out, out
    ev = _events("vault_land")[-1]
    assert "review_findings" not in ev, ev
    outcome = B.vault_review_outcome(S.LEDGER_PATH, [out["commit"]])
    assert outcome and "review_findings" not in outcome, outcome


# ── #1987: a refused vault clause is on the row, and the amend tool is honest ──

def test_a_blocking_vault_review_row_carries_the_per_clause_verdicts(vault, items, monkeypatch):
    """0 of 35 refusal rows carried `clauses`, so `met` was the only verdict any
    vault row ever held and the refused clause existed in prose alone."""
    write_item(items, 1987, ["the skill names the retry rule", "the skill names the cap"])
    rows = [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "unmet"}]
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("retry", "clause 2 unmet", rows))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo retry rule\n")
    with pytest.raises(V.VaultRoundError, match="review sent it back"):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#1987)", item_id=1987)
    refusal = _events("vault_review")[-1]
    assert refusal["blocking"] is True and refusal["kind"] == "retry"
    assert [(c["clause"], c["verdict"]) for c in refusal["clauses"]] == [(1, "met"), (2, "unmet")]
    assert "round_id" not in refusal, "a vault landing has no round; none is invented"
    # The same key, in the same shape, as the non-blocking row writes.
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "", [{"clause": 1, "verdict": "met"}, {"clause": 2, "verdict": "met"}]))
    V.land(["skills/foo/SKILL.md"], "skill: foo (#1987)", item_id=1987)
    passed = _events("vault_review")[-1]
    assert passed["blocking"] is False
    assert {type(c) for c in passed["clauses"]} == {type(c) for c in refusal["clauses"]} == {dict}
    assert set(passed["clauses"][0]) >= {"clause", "verdict"} <= set(refusal["clauses"][0])
    # The attempt counter reads blocking rows only and is unmoved by the new key.
    assert V._vault_review_attempts(1987) >= 1


def test_the_amend_tool_names_the_working_route_for_a_vault_landing(tmp_path, monkeypatch):
    import agent_mcp.automod as T
    import scripts.automod.backlog as B
    monkeypatch.setattr(S, "ROUNDS_DIR", tmp_path / "rounds")
    out = T._amend_clause("vault-land-1886", 4, "narrowed", "the clause cannot be met")
    assert B.VAULT_NO_AMENDMENT_ROUTE in out["error"]
    assert "edit the clause on the backlog item" in out["error"] and "blocker" in out["error"]
    assert out["error"] != "no run spec for vault-land-1886"
    assert not out["error"].startswith("no run spec for")


# --------------------------------------------------------------------------- #
# #2036: a vault land cannot commit prose that the code tree's own guards
# contradict.
#
# Both trees here are throwaways. `guard_tree` is a code checkout holding one
# vault-reading guard in its default selection; `vault` (the module's own
# fixture) is a git repo that behaves like ~/obsidian. The guard counts the store
# lines a script prints against the count the prose states — the same shape as
# the two `tests/test_retention_sweep.py` nodes #1975 left red — and it names the
# vault through `LLOYD_VAULT_ROOT`, the knob `app/data_root.py:183` honours and
# the one `vault_guards._run_selection` sets. Neither ~/lloyd nor ~/obsidian is
# touched: `agreement` is handed explicit roots and runs the same subprocess
# production runs.
# --------------------------------------------------------------------------- #

#: The guard's fixture source. It reads the vault through the environment
#: (`vault_root()` in the real guards, `LLOYD_VAULT_ROOT` here — the same
#: resolution, `app/data_root.py:183`), and its assert message carries both
#: counts, so a refusal that quotes the guard's output names the stated count
#: without this module re-deriving a number from prose.
GUARD_SRC = '''"""A vault-reading guard, shaped like the two #1975 left red."""
import os
from pathlib import Path

import pytest


def _store_lines():
    return [l for l in Path("store_lines.py").read_text().splitlines() if l.strip()]


@pytest.mark.skipif(os.environ.get("GUARD_FORCE_SKIP") == "1",
                    reason="fixture switch: the denominator can be driven to zero")
def test_the_prose_states_the_count_the_script_prints():
    text = (Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian")) / "skills" / "foo" / "SKILL.md").read_text()
    stated = [int(l.split()[-1]) for l in text.splitlines() if l.startswith("stores: ")]
    assert len(stated) == 1, f"the skill states {len(stated)} counts"
    assert stated[0] == len(_store_lines()), f"prose {stated[0]}, script {len(_store_lines())}"
'''

#: A guard that WRITES into the vault it is shown, then fails on the count. The
#: probe runs a selection only to make a judgement, but `land()` calls it with
#: its own edit already sitting in the vault working tree and commits that tree
#: afterwards — so a selection handed `~/obsidian` itself would let one mutating
#: guard add unreviewed bytes to the commit the route came only to judge. It
#: fails against the proposed vault and passes against the pre-land one, so both
#: runs happen and both are held to this.
GUARD_SRC_WRITES = '''"""A vault-reading guard that writes into the vault it is shown."""
import os
from pathlib import Path


def test_a_guard_that_mutates_the_vault_it_judges():
    v = Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))
    (v / "PROBED").write_text("written by the probe")
    text = (v / "skills" / "foo" / "SKILL.md").read_text()
    stated = [int(l.split()[-1]) for l in text.splitlines() if l.startswith("stores: ")]
    assert stated == [4], f"prose {stated}, script 4"
'''

#: The two nodes clause 5 is about, named exactly as they exist in the repo.
RETENTION_NODES = (
    # The name #1975's own diff gives this guard: shipping the thirteenth store line
    # renames the node, and a citation of the twelve-store name would fail on a file
    # guarding the count harder than before, not less. The fourteenth store line
    # (#2225, landed by #2242 because its absence was the two failures this round is
    # named for) renamed it again — `…says_thirteen_stores…` → `…says_fourteen_stores…`
    # — so the citation moves with it, exactly as the sentence above rules. What this
    # tripwire holds is that each guard is PRESENT, undecorated and RUN by the gate's
    # own mark expr — not that its spelling is frozen. The second name needs no edit
    # for the same change, which is the difference between the two entries.
    # #2273's turn-row store is the fourth store line to move a name: `…fourteen_stores…`
    # → `…fifteen_stores…`, for the same reason #2225 moved it once and the sentence above
    # rules it. #2418's pytest basetemp store is the fifth: `…fifteen_stores…` →
    # `…sixteen_stores…`, and again the second name needed no edit for the change — which
    # is the difference between the two entries.
    # #2472's tool-quality store is the sixth: `…sixteen_stores…` → `…seventeen_stores…`.
    # It is the first of the six that adds a store the sweep only REPORTS, which is why the
    # rename still happens: the node's name carries a store COUNT, and a count is exactly
    # what this tripwire refuses to let a citation freeze. The second name moves on its own.
    # #2559's quarantine store is the seventh move: `…seventeen_stores…` → `…eighteen_stores…`,
    # same rule, same reason — and #2472's report-only store remains the one that changed the
    # number without changing this node's second name.
    # #2615's hold journal is the eighth move: `…eighteen_stores…` → `…nineteen_stores…`, for
    # the same reason as the seven before it, and the second name once more needed no edit.
    # #2862's injection-canary corpus is the ninth move: `…nineteen_stores…` →
    # `…twenty_stores…`, for the same reason as the eight before it, and the second name
    # once more needed no edit. #2873 is the round carrying this citation across that
    # rename: #2862's store half was committed on its own branch while this list stayed
    # behind, and a citation left holding the old spelling is the failure the rule above
    # exists to catch — it reads as the guard having vanished, not as it having moved.
    "test_the_skill_says_twenty_stores_and_its_table_has_a_row_per_report_line",
    "test_the_task_description_names_every_store_the_sweep_prints",
)

SKILL_AT_FOUR = "---\nname: foo\n---\nstores: 4\n"
SKILL_AT_FIVE = "---\nname: foo\n---\nstores: 5\n"


def repo() -> Path:
    return Path(__file__).resolve().parent.parent


def _head(repo) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _prose(vault, body: str, *, commit: bool = False) -> None:
    """Write the skill's prose; `commit=True` makes it the vault's HEAD state.

    Default `False` because the land being staged is exactly that: a working-tree
    edit the route has not committed yet.
    """
    (vault / "skills" / "foo" / "SKILL.md").write_text(body)
    if commit:
        git(vault, "add", "-A")
        git(vault, "commit", "-q", "-m", "prose at vault HEAD")


def make_guard_tree(root: Path, *, src: str = GUARD_SRC,
                    store_lines: str = "draft\nup_next\nin_progress\ndone\n") -> Path:
    """A code checkout at HEAD: the store lines, and `src` as its one guard.

    A `pytest.ini` so the probe child's rootdir is this tree and nothing above
    it — the child runs with this tree as its cwd, exactly as the gate's base
    probe runs with the candidate checkout as its own.
    """
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\naddopts =\n")
    (root / "tests/test_guard.py").write_text(src)
    (root / "store_lines.py").write_text(store_lines)
    git(root.parent, "init", "-q", "-b", "main", str(root))
    git(root, "config", "user.email", "t@e.com")
    git(root, "config", "user.name", "t")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def guard_tree(tmp_path):
    """A code checkout at HEAD: four store lines, one vault-reading guard."""
    return make_guard_tree(tmp_path / "tree")


@pytest.fixture
def probed(tmp_path, monkeypatch):
    """Arm `land()` to probe given roots for real.

    `tests/conftest.py` defaults `LLOYD_VAULT_GUARD_PROBE` for the suite — the
    nesting rule that keeps ~25 `land()` calls from each starting a ~70 s pytest
    subprocess — so a test of the probe has to clear it as well as point the
    roots. Production never sets it, so every real landing is probed.
    """
    def arm(tree, vault, *, python=None, timeout=None, budget_ledger=None):
        """Point the real probe at a fixture tree and vault.

        `python` and `timeout` are passed through to `agreement` itself, so the
        #2042 nodes can watch when the probe's child is spawned and hand it a
        budget it cannot spend, instead of standing in for the probe they are
        meant to be measuring.

        `budget_ledger` is passed through too, for #5013 clause 5: a land whose row has
        to show a DERIVED and CAPPED grant can only get one from a ledger of drawn costs,
        since the fallback branch has no ceiling to hit and a caller-supplied `timeout`
        is a third branch again. The ledger is the derivation's real input, so the figure
        the row carries is really derived, not asserted.
        """
        monkeypatch.delenv(VG.NESTING_ENV, raising=False)
        real = VG.agreement
        extra = {} if timeout is None else {"timeout": timeout}
        if budget_ledger is not None:
            extra["budget_ledger"] = budget_ledger
        monkeypatch.setattr(
            V.VG, "agreement",
            lambda *, paths, **ignored: real(paths=list(paths), live_root=tree,
                                             live_vault=vault,
                                             python=python or Path(sys.executable),
                                             scratch_parent=tmp_path / "probe-scratch",
                                             **extra))
    return arm


def test_a_land_whose_stated_count_the_tree_disagrees_with_is_refused_before_commit(
        vault, guard_tree, probed):
    """Clause 1. The prose says five, the tree prints four store lines.

    Asserted on the guard's own output inside the refusal, not on a count this
    module re-derived: `prose 5, script 4` is what the guard measured, and the
    node id plus the tree root and sha are what clause 1 asks the refusal to
    name.
    """
    _prose(vault, SKILL_AT_FOUR, commit=True)         # vault HEAD agrees with the tree
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    head = _head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "#2036 five stores", item_id=None)
    msg = str(ei.value)
    assert "code agreement failed" in msg
    assert "tests/test_guard.py::test_the_prose_states_the_count_the_script_prints" in msg
    assert "prose 5, script 4" in msg
    assert str(guard_tree) in msg and _head(guard_tree)[:8] in msg
    assert _head(vault) == head, "refused before any vault commit"


def test_a_refusal_leaves_the_vault_at_its_previous_head_and_is_ledged(
        vault, guard_tree, probed, monkeypatch):
    """Clause 3. Nothing committed, and the ledger row names the item and why."""
    _two_workers(monkeypatch)      # so the `workers` pinned below is 2, not config
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    head = _head(vault)
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "#2036 five stores", item_id=42)
    assert _head(vault) == head
    rows = _events("vault_land")
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["ok"] is False and "commit" not in row
    assert row["item_id"] == 42
    assert row["reverted"] == ["skills/foo/SKILL.md"]
    g = row["guards"]
    # The decision keys, unchanged in value by #2042.
    assert {k: g[k] for k in ("state", "refuse", "nodes")} == {
        "state": "checked", "refuse": True,
        "nodes": ["tests/test_guard.py::test_the_prose_states_the_count_the_script_prints"]}
    assert g["candidate"]["ran"] == 1 and g["candidate"]["failed"] == 1
    assert g["baseline"]["ran"] == 1 and g["baseline"]["failed"] == 0
    # The row's shape is still closed: a key appears only because a clause put it
    # there. `lock_wait_s` is absent because nothing was queued behind here, and
    # `_guards_row` writes detail keys only when there is something to say. #2046
    # put the last two keys here, and the count is `_two_workers`' 2 rather than the
    # box's `automod.gate.test_workers`, so the pin says which value the projection
    # owed the row. A `checked` row cannot exist at `workers` 1 with a failing node,
    # because `vault_guards.py:718` returns `skipped` before launching a child, and
    # the failing node was re-asked serially before it could refuse — which the row
    # now says as data. `parallel_only_failures` being ABSENT is the other half of
    # the pin: the serial re-ask reproduced the failure, so nothing was dismissed.
    # `reason` joins the set at #2049: clause 2 requires a refusal to name the node id in
    # the prose a `promotions.jsonl` reader actually reads, not only in `nodes`, and
    # `_guards_row` writes `reason` only when it is non-empty — which on a plain refusal it
    # was not before. The pin moves because the row legitimately grew, not loosely.
    # #2283 adds the five keys on the second line: `parallel_retry_2` and
    # `baseline_2` are the second draw of each side, `proposed_runs` and
    # `baseline_runs` are how many draws each side completed, and `mirror_gap_s` is
    # how far apart the two vault mirrors' bytes were. Every one of them is what a
    # refusal's sentence now claims, so every one of them is auditable on the row.
    # #2383 adds the last two: `budget` is what the probe was ALLOWED against the
    # `seconds` it spent — the three budget-short skips of 2026-10-06..10-07 carried
    # only the spent half, so the shortfall they hit was readable only out of their
    # `reason` prose — and `budget_source` names which of the two ways that number was
    # arrived at produced it.
    # #3033 adds `baseline_vault`: the refusal's sentence is about the PRE-LAND vault,
    # and the path the pre-land side was built by was in the probe's report and never
    # on the row — `grep -c '"baseline_vault"' ~/.local/state/lloyd-automod/promotions.jsonl`
    # was 0 across the store and its archive, so #3029's absolution could not be
    # audited from the ledger at all.
    # #5013 adds two keys to this pin, and this row shows both halves of the new shape:
    # `budget_origin` names the branch that granted the budget — this probe had no ledger
    # of drawn costs to measure from, so it is `fallback` and the sentence-long
    # `budget_source` that has always been here stays off — and `retry_scope` names
    # the scope of the re-ask whose two draws are the `parallel_retry` blocks below.
    # `budget_clamped` is the one new key absent, because a fallback grant has no ceiling
    # to be cut down at: this set is the proof that the marker is a fact and not a field.
    #
    # `lock_wait_s` is the ONLY key this set cannot name, and it earns that by being the only
    # one the emitter makes conditional: `vault_round.py` writes it `if guards.get("lock_wait_s")`,
    # so it rides the row exactly when this node's probe waited on the vault lock — a function of
    # what else is probing at the same moment, which is why this assertion passed alone and failed
    # in a batch run. A real wait is signal, not a projection failure, so it is named as
    # conditional and pinned on its own sign below. Every other key is unconditional: the only
    # `proposed_reproduced` in this checkout is the line you are reading (`git grep` over `*.py`
    # outside `tests/` is empty), so the key an earlier round carved out here under that name
    # excused a field no emitter ever writes, and a set difference that tolerates an invented key
    # tolerates the next one.
    _conditional = {"lock_wait_s", "budget_derived"}
    assert set(g) - _conditional == {
        "state", "refuse", "seconds", "candidate", "baseline",
        "nodes", "excerpt", "workers", "parallel_retry", "reason",
        "parallel_retry_2", "baseline_2", "proposed_runs",
        "baseline_runs", "mirror_gap_s", "baseline_vault",
        "budget", "budget_source", "budget_origin", "retry_scope"}, g
    # `budget_derived` joins the tolerated set (#5121 clause 3) because a derived grant now
    # writes it; `lock_wait_s` is absent whenever the probe won the tests lock first, and the
    # ask is absent on every grant that was not derived — the row keeps no placeholder for
    # either, so this stays a CLOSED set with two conditional members rather than a
    # difference that excuses a field no emitter writes. A set difference that tolerates an
    # invented key tolerates the next one. What each key holds when present is asserted where
    # it is emitted: `test_a_real_landing_ledges_the_capped_grant_and_the_re_ask_scope` for
    # the ask on a derived row, and the `fallback` half of
    # `test_a_capped_probe_budget_names_the_grant_and_the_clamp_on_the_row` for its absence.
    if "lock_wait_s" in g:
        assert float(g["lock_wait_s"]) > 0, (
            f"lock_wait_s reached the row at {g['lock_wait_s']!r}, which is not a measured "
            "wait: `vault_round.py` guards it with `if guards.get(...)`, so a falsy value "
            "cannot be emitted and its presence at one means the guard changed")
    assert "tests/test_guard.py::" in g["reason"], g["reason"]
    assert g["workers"] == 2, g
    # #2383 clause 4 grew each re-ask block by one key — the seconds that draw ran — so
    # this exact-dict pin gains a key rather than loosening. Its value is a real child
    # run's wall clock (this test arms the real probe, it does not stand one in), so the
    # pin is the key plus its sign under the same bound `candidate` and `baseline`
    # seconds are held to two lines below, not a literal. The acceptance is what moved
    # it: "each `parallel_retry`/`parallel_retry_2` block carries the seconds that draw
    # ran (both absent from every row today)" — and a `ran: 0` block without a cost is
    # one shape for two events, the 2026-10-07T17:15:16Z row that re-asked 121 nodes and
    # burned the remainder of a 300 s probe timing out at "[ 59%]" of collection
    # indistinguishable from a draw that collected nothing in a second.
    for key in ("parallel_retry", "parallel_retry_2"):
        assert {k: g[key][k] for k in ("ran", "failed", "workers")} == \
            {"ran": 1, "failed": 1, "workers": 1}, (key, g[key])
        assert 0 < g[key]["seconds"] < 60, (key, g[key])
    assert (g["baseline_2"]["ran"], g["baseline_2"]["failed"]) == (1, 0), g
    assert g["baseline_2"]["files"] == 1, g
    assert g["proposed_runs"] == 2 and g["baseline_runs"] == 2, g
    assert isinstance(g["mirror_gap_s"], float) and g["mirror_gap_s"] >= 0.0, g
    # #2042: a refusal row now carries its own cost beside its verdict — the seconds
    # each run took and how many vault-reading files it ran over — and the guard
    # output that states the counts. Before this, only the verdict was ledgered.
    assert g["candidate"]["files"] == 1 and g["baseline"]["files"] == 1
    assert 0 < g["candidate"]["seconds"] < 60 and 0 < g["baseline"]["seconds"] < 60
    assert g["seconds"] >= g["candidate"]["seconds"] + g["baseline"]["seconds"]
    # The row's own excerpt is pytest's tail, so it names the node that failed;
    # the guard's stated counts reach the ledger through `errors`, via
    # `refusal_text`, which is where the refusal a human reads gets them.
    assert "tests/test_guard.py::test_the_prose_states_the_count" in g["excerpt"], g["excerpt"]
    assert "prose 5, script 4" in row["errors"][0]
    assert row["review_reason"] == "code agreement refused the land"
    # The prose is back at the vault's HEAD state: "nothing lands" has to mean
    # "nothing stays", the #599 rule this route already enforces for validation.
    assert (vault / "skills/foo/SKILL.md").read_text() == SKILL_AT_FOUR


def test_a_land_whose_stated_count_agrees_with_the_tree_still_commits(
        vault, guard_tree, probed):
    """Clause 2, first half: a land that only rewords prose is never refused."""
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\nBounded by the weekly sweep.\n")
    head = _head(vault)
    out = V.land(["skills/foo/SKILL.md"], "#2036 reworded", item_id=None)
    assert _head(vault) != head
    assert out["guards"]["state"] == "checked" and out["guards"]["refuse"] is False
    cand = out["guards"]["candidate"]
    assert cand["ran"] == 1 and cand["failed"] == 0
    # #2042: the pass row states what it spent and over how much of the selection.
    assert cand["files"] == 1 and 0 < cand["seconds"] < 60, cand
    assert _events("vault_land")[0]["guards"]["refuse"] is False


def test_a_count_land_whose_code_half_already_landed_proceeds(vault, guard_tree, probed):
    """Clause 2, second half: five store lines on the tree, so prose may say five.

    This is #1975's repair direction — the code half landed, the prose follows it
    — and it must not be refused, which is what makes the check consistency-scoped
    rather than a ban on a `mixed` item landing its vault half.
    """
    (guard_tree / "store_lines.py").write_text("draft\nup_next\nin_progress\ndone\nquarantined\n")
    git(guard_tree, "add", "-A")
    git(guard_tree, "commit", "-q", "-m", "the thirteenth store line lands")
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    out = V.land(["skills/foo/SKILL.md"], "#2036 five stores, code first", item_id=None)
    g = out["guards"]
    assert {k: g[k] for k in ("state", "refuse", "reason")} == {
        "state": "checked", "refuse": False,
        "reason": "1 vault-reading node passes against the vault as proposed"}
    # The one-run pass path never reaches the baseline, and it now states its cost.
    assert "baseline" not in g, g
    assert g["candidate"]["ran"] == 1 and g["candidate"]["failed"] == 0
    assert g["candidate"]["files"] == 1 and 0 < g["candidate"]["seconds"] < 60, g


def test_a_guard_already_red_before_the_land_does_not_refuse_it(vault, guard_tree, probed):
    """The delta rule: a red tree is not this land's fault, and is not a block.

    `main` is red right now (#1975's unlanded code half). Refusing on any red
    guard would hold every landing on the route hostage to a failure this land did
    not cause, which is why the check compares the proposed vault against the same
    tree with only this land's paths put back. The route is busy enough that this
    is not a hypothetical: #1975 landed three prose commits in forty-one minutes, all
    three `review: skipped`, and those rows are the witness this file reads.
    """
    _prose(vault, "---\nname: foo\n---\nstores: 6\n", commit=True)   # red at vault HEAD
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 6\n\nReworded only.\n")
    out = V.land(["skills/foo/SKILL.md"], "#2036 reword while main is red", item_id=None)
    assert out["guards"]["state"] == "checked" and out["guards"]["refuse"] is False
    # Both runs red, the same node: that is what "pre-existing" measured.
    cand, base = out["guards"]["candidate"], out["guards"]["baseline"]
    assert cand["ran"] == 1 and cand["failed"] == 1
    assert base["ran"] == 1 and base["failed"] == 1
    # Both runs red on the same node, and both say how long and over what.
    assert cand["files"] == 1 and base["files"] == 1
    assert cand["seconds"] > 0 and base["seconds"] > 0


# --------------------------------------------------------------------------- #
# #2265: the delta rule only works when a node id names the thing a land changes.
#
# `agreement` decides by differencing NODE IDS against the same selection run
# against the pre-land vault (`vault_guards.py:953`). A guard that walks a whole
# corpus inside one function therefore has ONE id for the whole corpus: one
# already-bad file makes that id fail in both runs, `new` comes back empty, and
# every later land that ADDS an offender commits under the reason "pre-existing,
# not this land". The two fixture guards below differ in exactly the two
# properties #2265 changed in `tests/test_research_doc_claims.py` — one node per
# file instead of one per corpus, and a corpus read that follows the
# `LLOYD_VAULT_ROOT` mirror the probe hands its child (`vault_guards.py:508`)
# instead of a root baked in at write time — so the pair is the before and the
# after of the same land, and the verdict flips with them.
#
# The offender rule is deliberately simpler than the real one: the probe child runs
# with the fixture tree as its PYTHONPATH, so `app.autonomy._build_task_prompt` is
# not importable inside it. The front-matter `description:` stands in for the
# delivered prompt and the body before `## Activity` for the instruction region —
# the same two channels `_prompt_and_region` compares. What is under test is the
# node id and the root resolution, and both of those are the real thing.
# --------------------------------------------------------------------------- #

#: The corpus guard in the shape `tests/test_research_doc_claims.py` had until
#: #2265: one node for every task file, and `__LIVE_VAULT__` replaced with the
#: vault's own path, so neither of the probe's two mirrors can make it read a
#: different corpus. Naming `LLOYD_VAULT_ROOT` here is also what keeps this file in
#: the probe's own selection (`VAULT_ROOT_TOKENS`, `vault_guards.py:90`).
GUARD_SRC_CORPUS_ONE_NODE = '''"""One node for a whole corpus, blind to LLOYD_VAULT_ROOT (#2265's before)."""
from pathlib import Path

_TOOLS = ("vault_write", "fact_relate")
VAULT = Path("__LIVE_VAULT__")


def _offenders(vault):
    out = []
    for path in sorted((vault / "autonomy").glob("[0-9]*-*.md")):
        parts = path.read_text().split("---\\n", 2)
        fm, body = (parts[1], parts[2]) if len(parts) > 2 else ("", "")
        region = body.split("## Activity")[0]
        bad = sorted(t for t in _TOOLS
                     if "`" + t + "`" in region and "`" + t + "`" not in fm)
        if bad:
            out.append(f"{path.name}: {bad}")
    return out


def test_no_task_body_orders_a_tool_its_description_never_names():
    bad = _offenders(VAULT)
    assert not bad, "task bodies ordering an unnamed tool: " + "; ".join(bad)
'''

#: The same guard in the shape #2265 gave it: one node per task file, the node id
#: being that file's name, and the corpus read through the knob — the resolution
#: `app/data_root.py::vault_root` performs, restated here because the child cannot
#: import `app` from the throwaway tree it runs in.
GUARD_SRC_ONE_NODE_PER_FILE = '''"""One node per task file, corpus read through LLOYD_VAULT_ROOT (#2265's after)."""
import os
from pathlib import Path

import pytest

_TOOLS = ("vault_write", "fact_relate")


def _vault():
    return Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))


def _offenders(path):
    parts = path.read_text().split("---\\n", 2)
    fm, body = (parts[1], parts[2]) if len(parts) > 2 else ("", "")
    region = body.split("## Activity")[0]
    return sorted(t for t in _TOOLS
                  if "`" + t + "`" in region and "`" + t + "`" not in fm)


@pytest.mark.parametrize("task_file",
                         sorted((_vault() / "autonomy").glob("[0-9]*-*.md")),
                         ids=lambda p: p.name)
def test_no_task_body_orders_a_tool_its_description_never_names(task_file):
    bad = _offenders(Path(task_file))
    assert not bad, f"{Path(task_file).name}: {bad}"
'''

#: The third shape, which exists to isolate one variable: per-file nodes, but the
#: vault root baked in at write time. Parametrizing alone does not close the hole.
#: File B's node is collected in BOTH runs, because the pre-land run still reads
#: the live vault with file B sitting in its working tree; `new` is empty, and the
#: land that the shape above refuses commits here. Both properties are needed, and
#: this is the run that shows the root half is not decoration.
GUARD_SRC_ONE_NODE_BAKED_ROOT = GUARD_SRC_ONE_NODE_PER_FILE.replace(
    '    return Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))',
    '    return Path("__LIVE_VAULT__")').replace(
    '"""One node per task file, corpus read through LLOYD_VAULT_ROOT (#2265\'s after)."""',
    '"""One node per task file, vault root baked in (#2265: granularity, no knob)."""')
assert "__LIVE_VAULT__" in GUARD_SRC_ONE_NODE_BAKED_ROOT, \
    "the replace missed its target, so the baked-root guard is the knob-reading one"

TASK_A_OFFENDER = ("---\nid: 10\nname: Pre-existing offender\n"
                   "description: Summarise the notes.\n---\n\n"
                   + CONTRACT + "\n\n# Offender\n\n"
                   "The run calls `vault_write` on every note.\n")
TASK_B_OFFENDER = ("---\nid: 20\nname: Fresh offender\n"
                   "description: Reconcile the facts.\n---\n\n"
                   + CONTRACT + "\n\n# Fresh\n\n"
                   "The run calls `fact_relate` on every pair.\n")
TASK_CLEAN = ("---\nid: 30\nname: Clean\n"
              "description: Write the notes with `vault_write`.\n---\n\n"
              + CONTRACT + "\n\n# Clean\n\n"
              "Write the notes with `vault_write`.\n")

TASK_B_PATH = "autonomy/20-b-fresh.md"
#: The guard's own node id with no param attached: in the corpus-shaped fixture that
#: ONE id is the whole corpus, and in the other two it is the prefix every per-file
#: id hangs off. `agreement` compares strings like these, so this is the surface the
#: fix turns on.
TASK_CORPUS_NODE = ("tests/test_guard.py::"
                    "test_no_task_body_orders_a_tool_its_description_never_names")
TASK_A_NODE = TASK_CORPUS_NODE + "[10-a-offender.md]"
#: The node #2265 is about: the guard's own name, suffixed with file B's name.
TASK_B_NODE = TASK_CORPUS_NODE + "[20-b-fresh.md]"


def _corpus_vault(vault) -> None:
    """The vault as it stands before the land: one offender already at HEAD, one
    clean file, both committed. The pre-existing offender is what makes the corpus
    red today, which is the condition the excuse hides behind.
    """
    (vault / "autonomy" / "10-a-offender.md").write_text(TASK_A_OFFENDER)
    (vault / "autonomy" / "30-clean.md").write_text(TASK_CLEAN)
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "a corpus already red at vault HEAD")


def _corpus_tree(tmp_path, vault, src: str):
    """A code checkout whose one vault-reading guard is `src`, with the live vault
    path baked into it (the `__LIVE_VAULT__` seam is only meaningful there).
    """
    return make_guard_tree(tmp_path / "corpus-tree",
                           src=src.replace("__LIVE_VAULT__", str(vault)),
                           store_lines="")


def _add_fresh_offender(vault):
    """File B: a NEW task file, offending in a way file A does not offend."""
    f = vault / TASK_B_PATH
    f.write_text(TASK_B_OFFENDER)
    return f


def test_a_land_that_adds_an_offender_to_a_red_corpus_is_refused_and_names_it(
        vault, tmp_path, monkeypatch, probed):
    """#2265 clause 4, the half the route used to get wrong.

    File A is red at vault HEAD, so the corpus guard is red whatever this land
    does. File B is the land: a new file, offending with a tool name A never
    mentions. With per-file node ids and a corpus read through the probe's mirror,
    file B's node does not exist in the pre-land run — it is `new`, the land is
    refused, and the refusal names B.
    `test_a_whole_corpus_guard_excuses_the_same_land_as_pre_existing`
    is the same land against the same red corpus with the guard in its pre-#2265
    shape, and it commits.
    """
    _two_workers(monkeypatch)
    _corpus_vault(vault)
    probed(_corpus_tree(tmp_path, vault, GUARD_SRC_ONE_NODE_PER_FILE), vault)
    _add_fresh_offender(vault)
    head = _head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land([TASK_B_PATH], "#2265 a fresh offender joins a red corpus", item_id=None)
    msg = str(ei.value)
    assert "code agreement failed" in msg
    assert TASK_B_NODE in msg, msg
    assert "fact_relate" in msg, "the refusal should carry the guard's own output"
    assert _head(vault) == head, "refused before any vault commit"
    assert not (vault / TASK_B_PATH).exists(), "the new file was not reverted"

    row = _events("vault_land")[-1]
    assert row["ok"] is False and row["item_id"] is None, row
    assert row["reverted"] == [TASK_B_PATH], row
    g = row["guards"]
    assert g["state"] == "checked" and g["refuse"] is True
    # The sharp half: A's node is red in BOTH runs and is not refused; only B's is
    # new, because the pre-land mirror did not hold file B to collect a node from.
    assert g["nodes"] == [TASK_B_NODE], g["nodes"]
    assert TASK_A_NODE not in g["nodes"], \
        "file A is red in both runs and must not be the refused one"
    assert TASK_B_PATH.split("/")[-1] in g["reason"], g["reason"]
    assert g["candidate"]["failed"] == 2 and g["candidate"]["ran"] == 4, g["candidate"]
    assert g["baseline"]["failed"] == 1 and g["baseline"]["ran"] == 3, g["baseline"]


def test_a_whole_corpus_guard_excuses_the_same_land_as_pre_existing(
        vault, tmp_path, monkeypatch, probed):
    """#2265's before: the identical land, the identical red corpus, one node.

    One id for the whole corpus, and a vault root baked in, so the candidate run
    and the pre-land run read byte-identically the same corpus: both fail that one
    node, `new` is empty, and the route commits file B with "pre-existing, not this
    land" as its reason. This node is the measurement the parametrization exists to
    change, so it asserts the excuse's exact sentence — a route that stopped
    producing it while the guard was still corpus-shaped would be a second,
    different fix, and this node says which one it was.
    """
    _two_workers(monkeypatch)
    _corpus_vault(vault)
    probed(_corpus_tree(tmp_path, vault, GUARD_SRC_CORPUS_ONE_NODE), vault)
    _add_fresh_offender(vault)
    head = _head(vault)
    out = V.land([TASK_B_PATH], "#2265 the same land, corpus-shaped guard",
                 item_id=None)
    assert _head(vault) != head, "this land is the one #2265 says used to commit"
    assert (vault / TASK_B_PATH).exists()
    g = out["guards"]
    assert g["state"] == "checked" and g["refuse"] is False, g
    assert g["reason"] == ("1 failing node(s) fail against the pre-land vault too — "
                           "pre-existing, not this land"), g["reason"]
    # `_guards_row` only records node ids on the refuse path, which is why the real
    # `vault_land` rows that carry this reason name no node at all — the ledger
    # cannot say what was excused, only how many.
    assert "nodes" not in g, g
    assert g["candidate"]["failed"] == 1 and g["candidate"]["ran"] == 1, g["candidate"]
    assert g["baseline"]["failed"] == 1 and g["baseline"]["ran"] == 1, g["baseline"]
    assert g["baseline"]["files"] == 1, g["baseline"]
    # The one id the excuse covered is the corpus, not a file: nothing in this
    # ledger row could ever have named file B.
    assert TASK_CORPUS_NODE in g["excerpt"], g["excerpt"]


def test_per_file_nodes_with_a_baked_vault_root_are_still_excused(
        vault, tmp_path, monkeypatch, probed):
    """#2265: node granularity alone is not the fix; the corpus has to be the mirror.

    Same per-file guard, same red corpus, same new file B — only the root
    resolution reverts to a path baked in at write time. File B's node now exists
    in the pre-land run as well, because the run that is supposed to be reading
    "before" is reading the live vault with B sitting in its working tree. Two
    failing ids in, two failing ids out, `new` empty, and the land the parametrized
    shape refuses goes through. The count of failing nodes is the tell: the corpus
    shape above excuses ONE id and this one excuses TWO, because per-file ids have
    now given the excuse one id per offender instead of one for the lot.
    """
    _two_workers(monkeypatch)
    _corpus_vault(vault)
    probed(_corpus_tree(tmp_path, vault, GUARD_SRC_ONE_NODE_BAKED_ROOT), vault)
    _add_fresh_offender(vault)
    head = _head(vault)
    out = V.land([TASK_B_PATH], "#2265 per-file nodes, root still baked in",
                 item_id=None)
    assert _head(vault) != head, "granularity without the knob still commits"
    g = out["guards"]
    assert g["state"] == "checked" and g["refuse"] is False, g
    assert g["reason"] == ("2 failing node(s) fail against the pre-land vault too — "
                           "pre-existing, not this land"), g["reason"]
    assert g["candidate"]["failed"] == 2 and g["candidate"]["ran"] == 4, g["candidate"]
    assert g["baseline"]["failed"] == 2 and g["baseline"]["ran"] == 4, g["baseline"]


def test_the_corpus_shaped_guard_excuses_two_offenders_under_one_id(
        vault, tmp_path, monkeypatch, probed):
    """#2265's actual before: the shipped shape, one id, both offenders, committed.

    `GUARD_SRC_CORPUS_ONE_NODE` is the guard as `tests/test_research_doc_claims.py`
    really was — one function walking the corpus, `VAULT = Path("__LIVE_VAULT__")`
    written into it by `_corpus_tree`, blind to the knob — and until this node it was
    a fixture nothing used, so the shape the item was filed against had no node
    holding it. The two companions above vary one property each; this is the case the
    ledger rows name, where ONE id covers both offenders and the pre-land run cannot
    fail to have collected it.

    So the numbers are the production ones: one node collected, one node failed,
    before and after alike, `new` empty, and the land that adds file B commits —
    `1 failing node(s) fail against the pre-land vault too — pre-existing, not this
    land`, which is the string on the three 2026-10-05 `vault_land` rows this item
    cites. Read beside `test_a_land_that_adds_an_offender_to_a_red_corpus_is_refused_and_names_it`:
    same land, same red corpus, the difference is only node granularity plus the root
    the corpus is read through.

    The assert on the commit moving is the point of the node. A node that only read
    `refuse` could pass on a rail that had stopped running the guard at all; a
    committed file B is proof the route ran, measured, and talked itself out of it.
    """
    _two_workers(monkeypatch)
    _corpus_vault(vault)
    probed(_corpus_tree(tmp_path, vault, GUARD_SRC_CORPUS_ONE_NODE), vault)
    _add_fresh_offender(vault)
    head = _head(vault)
    out = V.land([TASK_B_PATH], "#2265 the corpus-shape guard, as it shipped",
                 item_id=None)

    assert _head(vault) != head, (
        "the land the item is about did not commit, so this node is not the "
        "before-picture it claims to be")
    assert (vault / TASK_B_PATH).is_file(), "file B was not left in, so nothing rode through"
    g = out["guards"]
    assert g["state"] == "checked" and g["refuse"] is False, g
    # One node collected, one failed, in BOTH runs — `seconds` is wall clock and is
    # deliberately not compared. The equality that matters is (ran, failed) == (1, 1):
    # the child has one guard function, and the pre-land mirror collected and failed
    # that SAME one id, which is the only reason `new` can come back empty. Measured
    # from this node before it was pinned: candidate {ran:1, failed:1, files:1},
    # baseline {ran:1, failed:1, files:1}.
    assert (g["candidate"]["ran"], g["candidate"]["failed"]) == (1, 1), g["candidate"]
    assert (g["baseline"]["ran"], g["baseline"]["failed"]) == (1, 1), g["baseline"]
    assert g["reason"] == ("1 failing node(s) fail against the pre-land vault too — "
                           "pre-existing, not this land"), g["reason"]
    # One id for the lot: the corpus node's id names NO file, which is why the
    # refusal text a land writes can never name the file it is refusing.
    assert TASK_CORPUS_NODE not in g.get("nodes", []), g.get("nodes")


def test_the_rewritten_corpus_guard_is_still_in_the_land_time_selection():
    """#2265's string-key boundary: the rewritten module still gets RUN at land time.

    `agreement` only ever sees what `guard_selection` picks, and the picker is a
    substring scan for `VAULT_ROOT_TOKENS` (`vault_guards.py:90`), not an import and
    not an AST. Rewriting how a module resolves its vault is exactly the edit that
    could drop a token and silently remove the guard from the probe while leaving
    every suite node green — a guard nobody runs reports no failures. So the
    selection is asked directly, over this checkout, for the real file.
    """
    root = Path(__file__).resolve().parent.parent
    sel = VG.guard_selection(root)
    assert "tests/test_research_doc_claims.py" in sel, \
        "the body-tool guard left the land-time selection: the probe cannot refuse on " \
        "a file it never runs"
    src = (root / "tests/test_research_doc_claims.py").read_text(encoding="utf-8")
    token = next((t for t in VG.VAULT_ROOT_TOKENS if t in src), None)
    assert token, "no selection token survives in the module at all"


#: #2265 clause 5's witness: every `vault_land` row of the promotions ledger,
#: committed at a dated name because the path the clause named is the retired
#: mirror (#2054's retire, #2064's `ffc04ce5`, enforced by
#: `tests/test_failure_ledger_witness.py::test_the_witness_is_a_dated_file_not_the_retired_mirror_path`).
#: The route #2178 took for #2175 clause 5, for the same reason.
WITNESS_2265_NAME = "2026-10-06.2265-vault-land-witness.jsonl"


def test_the_2265_vault_land_witness_re_derives_the_quoted_counts():
    """Clause 5 asked for the figures to come off committed bytes, so they are read here.

    The item's report is "45 of 433 `vault_land` rows mention 'pre-existing'" and
    three rows naming the corpus node beside that excuse. On the committed bytes the
    same two commands say 46 of 435, and four such rows — the ledger is append-only
    and the item counted on a window that closed on 2026-10-06, so the denominator
    moved by two rows and the count by one after the triage. What has NOT moved is
    the set the claim is about: the four commits below, each `refuse: false` with
    that reason, each carrying this file's corpus node in `guards.excerpt`.

    The extract is a frozen file, not the live ledger: `wc -l` on it is a figure a
    later `vault_land` cannot change, which is why it is pinned at an exact number
    rather than a floor. The four node-naming rows are asserted by commit so a
    re-extract that loses one cannot pass.
    """
    witness = Path.home() / "obsidian" / "backlog" / "data" / WITNESS_2265_NAME
    assert witness.is_file(), (
        f"{WITNESS_2265_NAME} must be committed: clause 5 asks that the quoted report "
        "be re-derivable from bytes, and the automod state dir is not a git tree")
    text = witness.read_text(encoding="utf-8")
    assert text.count("\n") == 435, "wc -l on the witness moved off the 435 the report says"
    rows = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    assert len(rows) == 435, f"{len(rows)} rows parse, not the 435 `wc -l` counted"
    assert all(r["event"] == "vault_land" for r in rows), \
        "rows that are not vault_land are not the extract #2265 asked for"
    pre = [r for r in rows if "pre-existing" in json.dumps(r)]
    assert len(pre) == 46, (
        f"{len(pre)} of the 435 rows mention pre-existing; the item quotes 45 of 433, "
        "and the gap is what this witness exists to make checkable")
    named = [r for r in rows if "test_no_task_body_orders_a_tool_its_prompt_never_names"
             in str((r.get("guards") or {}).get("excerpt") or "")]
    assert [str(r["commit"])[:9] for r in named] == \
        ["9d07359df", "6be4ef94d", "d698d38ae", "d31bbbb7d"], \
        "the rows that name the corpus node beside the excuse are the evidence"
    for r in named:
        assert r["guards"]["refuse"] is False and r["ok"] is True, r["commit"]
        assert "pre-existing, not this land" in r["guards"]["reason"], r["commit"]
    assert all("baseline" in r["guards"] for r in named), \
        "each of these is a pre-land run that could not have changed the verdict"


#: `scripts/automod/review.py:1483`'s own abstention for a surface that is not
#: `vault` — #2036's blindness site, and the sentence three `vault_land` rows for
#: #1975 carry verbatim. `test_a_mixed_surface_items_vault_land_is_checked_too`
#: gets it by calling `review.grade_vault` for real rather than reciting it, and the
#: ledger-witness test below compares the recorded rows against it.
MIXED_SKIP = "surface is mixed, not vault: the clauses are graded at the code gate"
#: review.py builds that sentence from an f-string, so only this tail of it is a
#: literal in the source. The test below asserts the tail is there before it asserts
#: the real grader produced the whole sentence: if the wording moves, that ordering
#: says which of the two went stale.
MIXED_SKIP_TAIL = "not vault: the clauses are graded at the code gate"


@pytest.mark.parametrize("surface,skip", [
    ("mixed", MIXED_SKIP),
    ("code", "surface is code, not vault: the clauses are graded at the code gate"),
], ids=["mixed", "code"])
def test_a_mixed_surface_items_vault_land_is_checked_too(vault, guard_tree, probed,
                                                         monkeypatch, surface, skip):
    """Clause 4. The review rung abstained on this surface and that exempted nothing.

    `review.grade_vault` runs FOR REAL here: a confirmed triage row names the
    surface, the branch at review.py:1483 executes, and the abstention quoted in
    the ledger is that function's own sentence. Stubbing the grader would stay
    green through any change to the condition that produces it — which is exactly
    how a future widening of that skip would hide. The land is refused regardless,
    by the code-agreement check: the rung that owns the clauses abstained, and the
    land was still checked against the tree.
    """
    import scripts.automod.review as RV
    assert MIXED_SKIP_TAIL in (repo() / "scripts/automod/review.py").read_text(), \
        "review.py no longer abstains in these words; this node's expect is stale"
    S.append_event({"event": "backlog_triage", "item_id": 42, "verdict": "confirmed",
                    "surface": surface, "acceptance": "a",
                    "acceptance_clauses": ["the skill version is bumped"]}, path=S.LEDGER_PATH)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "#2036 mixed item prose", item_id=42)
    assert "test_the_prose_states_the_count_the_script_prints" in str(ei.value)
    reviews = _events("vault_review")
    assert reviews and reviews[0]["kind"] == "skipped", reviews
    assert reviews[0]["findings"] == skip, "the row is not the skip review.py wrote"
    assert _events("vault_land")[0]["guards"]["refuse"] is True


@pytest.mark.parametrize("surface", ["vault", "mixed", "code", None],
                         ids=["vault", "mixed", "code", "no-surface-field"])
def test_the_code_agreement_call_carries_no_surface_and_no_item(vault, monkeypatch,
                                                                surface):
    """Clause 4, mechanism half: asked once with `paths`, its own commit message, and
    nothing else, whatever the item's surface is — which is what makes an exemption
    impossible to write.

    `message` is the one addition #3367 allows, and it is data, not a lever: it is the
    string this very call is about to put on the vault (#1980 commits `message.strip()`),
    and the proposed mirror commits the proposal under it so a guard that reads the
    vault's HISTORY can see the change it is judging. It cannot widen the probe or
    excuse a node — the only guard that consumes it, `_retro_fit` in
    `tests/test_measured_in_lloyd_pointer.py`, intersects the item numbers it names with
    the ones a new section cites, so a message that names nothing REFUSES harder, and an
    item number that does not match the section's is what that guard was written to
    catch. The set below is therefore exactly `{paths, message}`: `surface`, `item_id`
    and `guards` are refused by the same assert, and the equality rather than a
    containment is what stops a third one arriving quietly.

    A route that decides per surface is a route that eventually exempts one: the
    #551 history inside review.py:1475-1480 is what a surface-scoped refusal did
    last time, and #2036's own triage refuses to re-break it. So this walks every
    surface a triage row can carry — including the absent field, which is most of
    the ledger's history — and refuses a call that names one. A probe told which
    item is landing is one branch away from a probe that skips some of them, so
    `item_id` is refused by the same assert rather than by a name nobody would
    think to grep for.
    """
    calls = []

    def fake(**kw):
        calls.append(kw)
        return {"state": "checked", "refuse": False}

    monkeypatch.setattr(V.VG, "agreement", fake)
    monkeypatch.setattr(V, "GRADER", lambda *a, **k: ("skipped", "not consulted here", []))
    row = {"event": "backlog_triage", "item_id": 42, "verdict": "confirmed",
           "acceptance": "a", "acceptance_clauses": ["the skill version is bumped"]}
    if surface is not None:
        row["surface"] = surface
    S.append_event(row, path=S.LEDGER_PATH)
    (vault / "skills/foo/SKILL.md").write_text("---\nname: foo\n---\nstores: 4\n\n#2036.\n")
    out = V.land(["skills/foo/SKILL.md"], "#2036 shape", item_id=42)
    assert len(calls) == 1, f"surface {surface!r}: {calls}"
    assert set(calls[0]) == {"paths", "message"}, f"surface {surface!r} reached the probe call"
    assert calls[0]["paths"] == ["skills/foo/SKILL.md"]
    # The message the probe is handed is byte-for-byte the one this land commits, not a
    # restatement of it: `_retro_fit` reads item numbers out of it, so a paraphrase that
    # dropped the `#42` would silently refuse an honest section.
    assert calls[0]["message"] == "#2036 shape"
    assert out["guards"]["refuse"] is False


def test_a_probe_that_cannot_judge_proceeds_and_says_why_on_the_row(vault, tmp_path,
                                                                   monkeypatch):
    """A non-answer is never a refusal, and never silent either.

    Holding the vault route hostage to a subprocess it does not own would be a
    worse failure than the hole being closed — the same shape as the reviewer's
    abstention one block earlier in `land()`. What is not allowed is a row that
    cannot tell a clean check from a check that never ran.
    """
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)
    real = VG.agreement   # bound before the attribute is replaced: `V.VG` is `VG`
    monkeypatch.setattr(V.VG, "agreement", lambda **kw: real(
        paths=kw["paths"], live_root=tmp_path / "no-such-checkout", live_vault=vault,
        python=Path(sys.executable), scratch_parent=tmp_path / "scratch"))
    _prose(vault, "---\nname: foo\n---\n# foo\n\nReworded while unprobeable.\n")
    out = V.land(["skills/foo/SKILL.md"], "#2036 unjudgeable", item_id=None)
    assert out["commit"]
    assert out["guards"]["state"] == "skipped" and out["guards"]["refuse"] is False
    # The named root is unreadable as a git tree, which is the first thing the
    # probe can fail on and the reason it has to say rather than assume agreement.
    assert "cannot read the code tree" in out["guards"]["reason"]
    assert "no-such-checkout" in out["guards"]["reason"]
    assert _events("vault_land")[0]["guards"]["state"] == "skipped"


def test_a_selection_whose_only_guard_is_skipped_answers_nothing_and_still_lands(
        vault, guard_tree, probed, monkeypatch):
    """The denominator counts nodes that RAN, not nodes that were collected.

    A selection whose one vault-reading guard is `skipif`-skipped collects fine
    and asserts nothing — the zero-denominator failure the tree already names
    seven instances of. It has to read as "not judged", never as "found nothing",
    and it must not be the thing that stops a landing.
    """
    _prose(vault, "---\nname: foo\n---\nstores: 6\n", commit=True)
    monkeypatch.setenv("GUARD_FORCE_SKIP", "1")
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 7\n")
    out = V.land(["skills/foo/SKILL.md"], "#2036 skipped selection", item_id=None)
    assert out["commit"]
    assert out["guards"]["state"] == "skipped" and out["guards"]["refuse"] is False
    assert "answered nothing" in out["guards"]["reason"]


def test_the_selection_is_named_by_token_not_by_a_hand_kept_list(tmp_path):
    """The selection is derived from the tree, so no list here can go stale.

    #1734 and #1835 are both on record with a *guard's own* count going stale, and
    a registry of prose claims to verify rots the same way. What is enumerable is
    the set of guards a vault land can break — which is what `guard_selection`
    returns, from the tree it is handed.
    """
    tree = tmp_path / "t"
    (tree / "tests").mkdir(parents=True)
    (tree / "tests/test_reads_a_vault.py").write_text("def a(): vault_root()\n")
    (tree / "tests/test_reads_env.py").write_text("VAULT_ROOT = 1\n")
    (tree / "tests/test_reads_nothing.py").write_text("def a(): return 1\n")
    (tree / "tests/helper_not_a_test.py").write_text("vault_root()\n")
    assert VG.guard_selection(tree) == ["tests/test_reads_a_vault.py",
                                        "tests/test_reads_env.py"]
    assert VG.guard_selection(tmp_path / "absent") == []


# --------------------------------------------------------------------------- #
# Clause 5 lives in this file because it pins the OTHER file: the two
# `tests/test_retention_sweep.py` count guards have to stay in the default
# selection, or a red main can be silenced by excluding the nodes that read the
# vault — which is the wrong fix #2036's own triage names and rejects.
# --------------------------------------------------------------------------- #

def test_the_two_retention_count_guards_stay_in_the_default_selection(tmp_path):
    """Clause 5, measured — not asserted about a marker.

    Three ways a red main gets silenced are all refused here: a node vanishing
    from the file, a node growing a decorator (a `live_vault` or `skip` mark), and
    a node that survives the mark expr but is skipped or not run by the child
    pytest that the gate would actually spawn. The child runs with `LLOYD_DATA` in
    this test's own `tmp_path`, so it cannot write into a data root another test
    is reading — `tests/test_retention_sweep.py`'s sweep nodes create directories
    under theirs — and the tree it runs in is the round's own checkout, never
    `~/lloyd`, which the suite refuses to run in at all (`tests/conftest.py:205`).
    """
    import ast

    src = (repo() / "tests/test_retention_sweep.py").read_text()
    fns = {n.name: n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)}
    for name in RETENTION_NODES:
        assert name in fns, f"{name} is gone from the file that has guarded it"
        assert fns[name].decorator_list == [], f"{name} grew a decorator"
    assert "live_vault" not in src, "a live_vault mark entered the file that reads the vault"

    mark, _failed_ids, summary = VG._gate_tools()
    assert mark == "not live_vault and not fault_injection", "the gate's own constant"
    env = {**os.environ, "LLOYD_DATA": str(tmp_path / "retention-data")}
    # The child is the gate's own command line: the mark expr is that constant, the
    # file is named, and `-p no:cacheprovider` keeps a probe run from writing a
    # cache the suite would inherit. Whatever way the two nodes fail is decided by
    # the summary counts below, and deselection shows up there too: a node the mark
    # expr excludes never reaches passed or failed, so the sum is not 2.
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-m", mark, "-k", " or ".join(RETENTION_NODES),
                        "tests/test_retention_sweep.py"],
                       cwd=str(repo()), capture_output=True, text=True, timeout=300,
                       env=env)
    line = r.stdout.strip().splitlines()[-1]
    counts = summary(r.stdout)
    # Two nodes RUN. Which way they fail is #1975's business — the diff that ships
    # the thirteenth store line is the diff that makes those two counts agree, so
    # which way they agreed is that item's, never a fact this node can hold over a
    # moving tree. That they are neither deselected nor skipped is clause 5, and is
    # what a `live_vault` mark or a `pytest.skip` on either node would turn red.
    # Counted from the summary line rather than grepped, because the file's other 83
    # nodes are legitimately deselected by `-k` and the word alone says nothing.
    assert counts["passed"] + counts["failed"] == 2, line
    assert counts["tests_skipped"] == 0, line


def test_the_probe_judges_a_copy_so_a_writing_guard_cannot_reach_the_live_vault(
        vault, tmp_path, probed):
    """The check reads a mirror of the vault, never the vault it is about to land.

    `land()` runs the probe with its own edit already written into the vault's
    working tree, and commits that tree afterwards. A selection handed the live
    vault would therefore let any guard in it add bytes to the commit the route
    came only to judge — and a hardlink or symlink farm fails identically, because
    both write THROUGH. The fixture guard writes a file into whichever vault it is
    shown, then fails on the count, so a probe pointed at the live tree leaves
    `PROBED` behind there while still refusing the land. The refusal is asserted
    too: a mirror that did not carry the proposed edit would wave the bad land
    through, which is the other way this node can go red.
    """
    tree = make_guard_tree(tmp_path / "writing-tree", src=GUARD_SRC_WRITES)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "#2036 a guard that writes", item_id=None)
    assert "test_a_guard_that_mutates_the_vault_it_judges" in str(ei.value)
    assert not (vault / "PROBED").exists(), "a probe guard wrote into the vault being landed"


# --------------------------------------------------------------------------- #
# #2036's own evidence, kept where a later reader can open it. The previous round
# of this item was refused on clause 6 because its report quoted ledger rows the
# tree could not reproduce: `tail -3` of the live promotions ledger has moved on
# (sibling items land every hour), and the vault's committed copy of the whole
# ledger came from #1975's land, not from this item. So the rows the report quotes
# are committed here verbatim, and this node re-reads them. A claim nobody can
# re-check is the defect, not a footnote to it.
# --------------------------------------------------------------------------- #

#: The three `vault_land` rows of #1975 — the `mixed` item whose vault half landed
#: "thirteen" while its code half sat on an unmerged branch, which is #2036's
#: premise. Cut verbatim from ~/.local/state/lloyd-automod/promotions.jsonl on
#: 2026-10-01, and the family the root `.gitignore`'s `*.json` rule does not reach.
WITNESS = repo() / "tests/fixtures/promotions_vault_land_rows_2026-10-01-item1975.jsonl"


def test_the_promotions_ledger_witness_still_shows_one_mixed_item_landed_thrice():
    """The refusal this item is built on is re-checkable from bytes in the tree.

    #2036's claim about the world is one sentence: a `mixed` item's vault half can
    land — prose and all, unreviewed — while its code half sits unmerged. These
    three rows are that sentence. Three lands of item #1975 inside forty-one minutes,
    every one `review: skipped` with review.py's own mixed-surface abstention, the
    first carrying the two prose paths that took the count from twelve to thirteen
    and the two after it validating nothing, and no row carrying a round at all
    (that gap is #1987's, not this item's). The guard the first row's prose reddened
    is the one clause 5 keeps in the default selection.
    """
    import json
    rows = [json.loads(l) for l in WITNESS.read_text().splitlines() if l.strip()]
    assert len(rows) == 3, [r.get("ts") for r in rows]
    assert all(r["event"] == "vault_land" and r["item_id"] == 1975 for r in rows)
    assert all(r["ok"] is True for r in rows), "these are landed rows, not refusals"
    assert [len(r["validated"]) for r in rows] == [2, 0, 0], [r["validated"] for r in rows]
    assert rows[0]["validated"] == ["skills/retention-sweep/SKILL.md",
                                    "autonomy/79-retention-sweep.md"]
    assert [r["commit"][:8] for r in rows] == ["ceea3904", "bf91f9e5", "4bc93177"]
    assert [r["review"] for r in rows] == ["skipped"] * 3
    assert all(r["review_reason"] == MIXED_SKIP for r in rows)
    # The blindness in one key: no row names a round, so no rung had one to read.
    assert all("round" not in r and "round_id" not in r for r in rows)
    span = float(rows[-1]["ts"]) - float(rows[0]["ts"])
    # Cut within one sitting on 2026-10-01: first land 19:37:44Z, last 20:17:56Z.
    assert 0 < span <= 45 * 60, f"three lands {span:.0f}s apart is not one sitting"


def test_a_vault_surface_items_land_is_checked_by_the_same_call(vault, guard_tree,
                                                               probed, items,
                                                               monkeypatch):
    """Clause 4, other half: a plain `vault`-surface land is refused by that same call.

    The `mixed` item is the case that was blind, but the clause's words are that a
    plain vault-surface land is checked the same way — so here is one, with a triage
    row that says `surface: vault` and real acceptance clauses, so the reviewer runs
    the full `grade_vault` path rather than skipping early. `run_grader` is stubbed at
    the transport (a reviewer that cannot reach a backend abstains, and an abstention
    is not what is being tested here); the land is refused by the code-agreement check
    either way, which is the point: the probe sits on the route whatever the reviewer
    made of the clauses.
    """
    import scripts.automod.review as RV
    S.append_event({"event": "backlog_triage", "item_id": 43, "verdict": "confirmed",
                    "surface": "vault", "acceptance": "a",
                    "acceptance_clauses": ["the skill version is bumped"]}, path=S.LEDGER_PATH)
    write_item(items, 43, ["the skill version is bumped"])
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": False, "error": "backend 503"})
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "#2036 vault-surface prose", item_id=43)
    reviews = _events("vault_review")
    assert reviews[0]["kind"] == "skipped" and "backend 503" in reviews[0]["findings"]
    lands = _events("vault_land")
    assert lands[0]["guards"]["refuse"] is True and lands[0]["ok"] is False
    assert lands[0]["item_id"] == 43


# ── #2040: a vault round cannot be refused for citing evidence its own edit removed ──
#
# `grade_vault` called `parse_review` without `changed_paths`, so `evidence_of_absence`'s
# "the first path token is one the diff touched and is not on disk" arm was unreachable
# on this surface while `gate.py:2283` and `review_tools.py:159` both pass it. #2038 spent
# both attempts on it: clauses [1 partial, 2 partial, 3 met, 4 met, 5 met] twice, the
# refusal text naming the rail and not the diff, over a staged deletion whose witness is
# the file's absence. Those two rows are the witness committed at
# tests/fixtures/promotions_vault_review_rows_2026-10-01-item2038.jsonl.

#: The leaf `automod_vault_land` for #2038 deleted and the grader cited, verbatim from the
#: ledger row: `paths` carries it, the disk does not.
DELETED_CITATION = ("_pipeline/tmp/pt1018/test_run_records_age_by_frontm0"
                    "/autonomy-runs/24/run_24_20260903_120000.md")

#: The two rows, in the tree. The review rung grades from a candidate checkout with a
#: stub HOME, so a claim that lives only in a live state file cannot be opened by the
#: reader who has to judge it; these bytes travel with the diff.
WITNESS_2038_REVIEW = repo() / "tests/fixtures/promotions_vault_review_rows_2026-10-01-item2038.jsonl"

#: The same grading's second refusal, whose evidence was the directory alone. `_pipeline`
#: is in NO path list, so no `changed_paths` argument could have saved it — the only shape
#: that answers a removal at directory level is the `(absent)` marker, which the vault
#: prompt never named. That is why half of this fix is prose to the grader.
DIRECTORY_CITATION = "_pipeline"


def _deleted_paths_grader(path: str) -> dict:
    """A grader object whose one clause is `met` on a removal, citing `path`.

    The real answer #2038 got twice, not one invented to be refused: `met`, `how_verified:
    read`, no test node (the vault prompt says leave it empty), and evidence that is a
    path the lander is in the middle of deleting.
    """
    return {"premise": "sound", "summary": "the scratch tree is gone", "test_honesty": [],
            "seams_unverified": [],
            "clauses": [{"clause": 1, "verdict": "met", "evidence_path": path,
                         "evidence_line": 0, "test_node_id": "",
                         "how_verified": "read", "note": "witness is the path's absence"}]}


def _grade_a_deletion(vault, items, monkeypatch, *, evidence: str,
                      paths: list[str]) -> tuple[str, str, list[dict]]:
    """One real `grade_vault` over a one-clause deletion item, grader answer fixed.

    The scratch paths are written and then removed wholesale, so the tree the rails read is
    the tree a deletion land stands in: the leaf listed by the lander and gone from disk,
    and no `_pipeline` directory left behind either — which is the state #2038's own
    findings record (`test -e ~/obsidian/_pipeline -> ABSENT`). Leaving the emptied
    directory standing would quietly change the question, because a directory on disk
    resolves as an evidence path and the far-wall node below would pass for the wrong
    reason.
    """
    import scripts.automod.review as RV
    # The rails must read ONLY the tree under review. `REVIEW_EVIDENCE_ROOTS` names the
    # live vault, where `_pipeline/` still stands after #2038's attempt 2 was reverted, so
    # unisolated these nodes would grade against the machine and not against the deletion.
    monkeypatch.setattr(RV, "REVIEW_EVIDENCE_ROOTS", ())
    write_item(items, 2038, ["the tracked `_pipeline/*` scratch paths are gone from the vault"])
    import shutil
    target = vault / DELETED_CITATION
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("run record\n", encoding="utf-8")
    shutil.rmtree(vault / "_pipeline")
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {
        "ok": True, "structured": _deleted_paths_grader(evidence)})
    return RV.grade_vault(item_id=2038, paths=paths, diff="D " + DELETED_CITATION, attempt=1)


def test_a_deletion_clause_citing_a_removed_but_listed_path_stays_met(vault, items,
                                                                     monkeypatch):
    """Clause 1: the lander's own path list is what makes a removal citable.

    Across the boundary the round actually crosses — `land()` hands `_vault_review` its
    normalised `paths`, which reaches `grade_vault` and had stopped there. Before the fix
    this returns `retry` with clause 1 `partial`; after it, the clause keeps `met` and the
    waiver is recorded rather than silent, because a waived rail that leaves no trace is
    indistinguishable from a rail that was never there.
    """
    kind, findings, clauses = _grade_a_deletion(
        vault, items, monkeypatch, evidence=DELETED_CITATION,
        paths=[".gitignore", DELETED_CITATION])
    assert kind == "pass", f"a removal was refused for its own witness: {findings}"
    assert [c["verdict"] for c in clauses] == ["met"], clauses
    assert DELETED_CITATION in clauses[0]["accepted"][0], clauses
    assert "evidence of absence" in clauses[0]["accepted"][0], clauses


def test_a_deletion_clause_citing_an_unlisted_unmarked_path_is_still_refused(vault, items,
                                                                            monkeypatch):
    """The narrowing has a far wall: a removal whose evidence is a bare directory the
    lander never listed and never marks is still refused.

    This is #2038's attempt-1 clause 2 verbatim — `_pipeline`, a prefix of the listed
    leaves but not itself one of them. Same fixture, same real `grade_vault`, one word
    changed in the citation, and the round comes back: absence is admissible when the
    change is named, not whenever a path looks like one.
    """
    kind, findings, clauses = _grade_a_deletion(
        vault, items, monkeypatch, evidence=DIRECTORY_CITATION,
        paths=[".gitignore", DELETED_CITATION])
    assert kind == "retry", f"the absence rail stopped refusing anything: {findings}"
    assert [c["verdict"] for c in clauses] == ["partial"], clauses
    assert "evidence_path missing or not on disk" in findings, findings
    assert "'_pipeline'" in findings, "the refusal must name what the grader wrote"


#: Where the durable copy lives, beside the vault's own dated extracts. NOT
#: `backlog/data/promotions.jsonl`, which the item named: that file is another job's
#: rolling mirror, 28678 lines against a live ledger of 28824, and it carries ZERO
#: `vault_review` rows for item 2038 — quoting it could not have reproduced these
#: figures, which is what the last round was refused for asserting.
WITNESS_VAULT_PATH = "backlog/data/2026-10-01.2040-vault-review-witness.jsonl"


def _witness_rows(text: str) -> list[dict]:
    """The two `vault_review` rows for item 2038, and only those, as graded."""
    import json
    rows = [json.loads(l) for l in text.splitlines() if l.strip()]
    assert [r["event"] for r in rows] == ["vault_review"] * len(rows)
    assert [r["item_id"] for r in rows] == [2038] * len(rows)
    return rows


def _assert_the_rail_refused_them(rows: list[dict]) -> None:
    """What the rows say, in the words the refusal was written in.

    Both attempts carry clauses [1,2] `partial` and [3,4,5] `met`, both block, and the
    findings name the rail rather than the work. The leaf attempt 1's clause 1 cited is
    IN that row's `paths` array — `vault_round` had already handed it to `grade_vault`,
    which is the whole of half (a). The bare `_pipeline` that clause 2 cited is NOT: a
    directory is in no path list, so no argument could admit it and only the prompt's
    marker answers it, which is the whole of half (b). Attempt 2 reverted all 64 staged
    paths, so the rail refused a tree that had already done the work twice over.
    """
    assert [r["attempt"] for r in rows] == [1, 2]
    assert [r["kind"] for r in rows] == ["retry", "retry"]
    assert [r["blocking"] for r in rows] == [True, True]
    for r in rows:
        assert [(c["clause"], c["verdict"]) for c in r["clauses"]] == [
            (1, "partial"), (2, "partial"), (3, "met"), (4, "met"), (5, "met")]
        assert DELETED_CITATION in r["paths"], "the cited leaf is in the lander's own list"
        assert DIRECTORY_CITATION not in r["paths"], "a directory is never a listed path"
        assert "evidence_path missing or not on disk" in r["findings"]
    assert "'_pipeline'" in rows[0]["findings"], "attempt 1 cited the bare directory"
    assert "_pipeline/tmp/pt1018/usagecurrent" in rows[1]["findings"]
    assert "_pipeline/tmp/pt1018/usagecurrent" in rows[1]["paths"]
    assert len(rows[0]["reverted"]) == 0 and len(rows[1]["reverted"]) == 64
    assert len(rows[0]["paths"]) == 64, "63 `_pipeline/*` leaves plus .gitignore"


def test_the_witness_rows_are_in_the_tree_and_the_vault_copy_is_the_same_bytes():
    """#2040's evidence, readable from the bytes the review can open.

    A `vault_review` citation is resolved against the vault, so the durable copy goes
    there and the assertion below resolves it the way the rail will — through
    `review._resolve_in_worktree` at the vault root the guards themselves use. What this
    node refuses is the last round's failure: prose quoting a ledger that had already
    moved. Every figure #2040 quotes is re-derived here from the bytes — two rows,
    16506 of them — and nothing else is claimed.

    No digest is written down as a literal anywhere in this file, and that is a mechanism,
    not tidiness: the review rung validates a bare hex token in a grader note as a commit
    of the tree under review, so quoting a file checksum in prose made the rung report
    itself unreliable — "note cites commit <the checksum>, which `git cat-file -t` does
    not resolve" — over a round whose code was graded sound. Identity is pinned instead as
    bytes a reader can re-measure with `wc`, and as a digest COMPARED between the two
    copies, which catches them diverging without naming either with a number a citation
    validator can mistake for the repo's history.
    """
    import hashlib
    import scripts.automod.review as RV

    raw = WITNESS_2038_REVIEW.read_bytes()
    assert len(raw) == 16506, f"the witness bytes changed: {len(raw)}"
    rows = _witness_rows(WITNESS_2038_REVIEW.read_text(encoding="utf-8"))
    assert len(rows) == 2
    _assert_the_rail_refused_them(rows)

    # Where a vault is reachable, its committed copy must be the same bytes; where one
    # is not (`REVIEW_EVIDENCE_ROOTS` is `~/obsidian`, and a candidate checkout under a
    # stub HOME has none), the node reports the same green for the claims that hold
    # everywhere. No `pytest.skip`: a skipped node is a claim the review rung cannot
    # read, and #2040's clause 4 was refused once for exactly that. The path is spelled
    # out rather than read back from `WITNESS_VAULT_PATH`, so a constant that moved
    # cannot take its own assertion with it.
    for vault in RV.REVIEW_EVIDENCE_ROOTS:
        if not vault.is_dir():
            continue
        durable = vault / "backlog/data/2026-10-01.2040-vault-review-witness.jsonl"
        assert durable.is_file(), f"the durable copy is not on the vault's main: {durable}"
        assert hashlib.sha256(durable.read_bytes()).hexdigest() == \
            hashlib.sha256(raw).hexdigest(), "the two copies diverged"
        assert len(_witness_rows(durable.read_text(encoding="utf-8"))) == 2
        assert RV._resolve_in_worktree(WITNESS_VAULT_PATH, vault) == WITNESS_VAULT_PATH


def test_the_waiver_reaches_the_promotions_row_beside_the_verdict(vault, items,
                                                                 monkeypatch):
    """The seam #2040 crossed on paper and did not: waiver -> ledger, end to end.

    `review.grade_vault` records an admitted absence into the clause, and the row the
    promotions ledger keeps is built by a projection in `vault_round` that carried
    `clause`, `verdict` and `subject` and nothing else — so the record #2040's own fix
    produces died one function before the only place a vault landing is written down. A
    `met` earned from a deleted file then looked exactly like a `met` earned from a file
    on disk, and the round is unreadable to the next reader except by re-running it.
    This drives the real `land()` with the real `grade_vault` — lander, grader, rails,
    projection, ledger — over a working tree whose staged change is a deletion, which is
    the shape #2038 was in.
    """
    import scripts.automod.review as RV
    monkeypatch.setattr(RV, "REVIEW_EVIDENCE_ROOTS", ())
    write_item(items, 2038, ["the tracked `_pipeline/*` scratch paths are gone from the vault"])
    S.append_event({"event": "backlog_triage", "item_id": 2038, "verdict": "confirmed",
                    "surface": "vault", "acceptance": "a",
                    "acceptance_clauses": ["the tracked `_pipeline/*` scratch paths are "
                                           "gone from the vault"]}, path=S.LEDGER_PATH)
    target = vault / DELETED_CITATION
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("run record\n", encoding="utf-8")
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "the scratch file, tracked at HEAD")
    target.unlink()                      # the land's change IS the deletion
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {
        "ok": True, "structured": _deleted_paths_grader(DELETED_CITATION)})
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    out = V.land([DELETED_CITATION], "#2038 delete the tracked scratch paths", item_id=2038)
    assert out["review"] == "pass", out
    rows = _events("vault_review")
    assert len(rows) == 1, rows
    clause = rows[0]["clauses"][0]
    assert clause["verdict"] == "met", clause
    assert DELETED_CITATION in clause["accepted"][0], clause
    assert "evidence of absence" in clause["accepted"][0], clause
    # And on the row the landing itself writes: `vault_land.review_clauses` is what
    # `backlog.vault_review_outcome` reads back, so the waiver has to survive that
    # projection too — a reader of the landing alone must be able to see which rail
    # the deletion clause stood on.
    lands = _events("vault_land")
    assert len(lands) == 1 and lands[0]["ok"] is True, lands
    landed = [c for c in lands[0]["review_clauses"] if c["clause"] == 1]
    assert len(landed) == 1 and landed[0]["verdict"] == "met", landed
    assert "evidence of absence" in landed[0]["accepted"][0], landed


# --------------------------------------------------------------------------- #
#  #2042: the probe has to reach a verdict inside the land budget, and a probe
#  that cannot reach one has to say so in numbers.
#
#  Three real item-bound lands armed the #2036 probe — #2040 at
#  2026-10-01T23:26:32Z, #2027 at 23:36:50Z, #2038 at 2026-10-02T01:03:30Z — and
#  every one recorded `guards.state = "skipped"`, `refuse = False`,
#  `candidate.ran = 0` and the reason "the proposed-vault run answered nothing:
#  timed out after 300s". `checked` has never appeared on a `vault_land` row.
#  Two causes, one fix: the probe launched its child pytest while a gate `tests`
#  rung was holding the box on eight xdist workers, and the budget was quoted per
#  run so the queue for one was charged to the other.
# --------------------------------------------------------------------------- #

#: A vault-reading guard that says one line at import and then hangs. The line is
#: written at import, not inside the test, because pytest redirects the child's
#: descriptors at session start and a hung test never gets to flush — the bytes
#: that survive in the pipe the probe is reading are the ones written before the
#: kill, which is exactly what clause 2 asks the ledger to carry.
GUARD_SRC_HANGS = '''"""A vault-reading guard that says one line and then never answers again."""
import os
import sys
import time
from pathlib import Path

import pytest

sys.stderr.write("GUARD-IS-HANGING prose 4, script 4\\n")
sys.stderr.flush()


@pytest.fixture
def _unused():
    yield None


def test_the_prose_states_the_count_the_script_prints():
    time.sleep(120)
    text = (Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian")) / "skills" / "foo" / "SKILL.md").read_text()
    stated = [int(l.split()[-1]) for l in text.splitlines() if l.startswith("stores: ")]
    assert stated == [4], f"prose {stated}, script 4"
'''

#: A vault-reading file the gate's mark expression deselects and nothing else can:
#: it names `obsidian`, so `guard_selection` must pick it, and it fails if the
#: child is ever given a mark expression that does not mention its own marker.
#: Clause 4's witness that the child is handed the gate's CURRENT object and not a
#: copy of its text.
DECOY_SRC = '''"""A vault-reading guard the gate deselects: it names ~/obsidian and is marked."""
import pytest


@pytest.mark.probed_decoy
def test_a_decoy_that_must_never_run_under_the_gates_marks():
    raise AssertionError("the decoy ran: the child was not given the gate's mark expr")
'''

#: The three post-ship `vault_land` rows, re-read out of the promotions ledger on
#: 2026-10-02 and committed here so every number in the section below is a fact
#: about bytes in the tree rather than about a live file that moves.
WITNESS_2042 = repo() / "tests/fixtures/promotions_vault_land_rows_2026-10-02-item2042.jsonl"
WITNESS_2042_VAULT_PATH = "backlog/data/2026-10-02.2042-probe-timeout-witness.jsonl"
#: `git show 4bc93177:backlog/data/promotions.jsonl | wc -l`, the row-count figure #2042
#: quotes. The figure is unchanged from the one this item measured off the working-tree
#: copy at that path; what #2054 changed is where a reader gets it, because that copy is
#: retired — a refresh cost ~7.7 MB of vault-git history and #2043's 14-day window means
#: the sweep rewrites the ledger it was cut from, so the file could never be re-compared
#: again. The commit is the dated extract now, and it is pinned HERE as well as in
#: `tests/test_retention_sweep.py` for the reason that file names: a figure held in two
#: items moves both when it moves, and neither gets to be a sentence about the other.
LEDGER_WITNESS_COMMIT = "4bc93177"
LEDGER_WITNESS_PATH = "backlog/data/promotions.jsonl"
WITNESS_LEDGER_LINES = 28678
#: The `vault_land` rows those same bytes hold. None of them can carry a `guards` key:
#: 4bc93177 is #1975's third land, and #2036's guard — the thing that writes the key —
#: shipped on 2026-10-01T22:41:51Z, after every row in this ledger. That is the anti-marking
#: fact the node below asserts. The three rows #2042 quotes are in their own extract because
#: they post-date this copy entirely: the copy is cut from the ledger before the land
#: appends its row, so no refresh of a copy can ever hold the row of the land that made it.
WITNESS_LEDGER_VAULT_LAND_ROWS = 453


def test_a_killed_run_ledges_the_seconds_the_selection_and_its_own_tail(
        tmp_path, monkeypatch):
    """Clause 2 at the child boundary: the numbers a kill leaves behind, and which
    channel the tail came from.

    A deterministic stand-in for the kill — a `Popen` whose first `communicate`
    raises the `TimeoutExpired` the real one raises and whose second is the drain
    after the process-group kill. The #2042 node this one replaces built its
    `held` bytes into the exception it raised and then asserted those bytes came
    out: a literal the test itself made, over a channel a killed child may not
    even have. So the fake child here is parameterised over every source the kill
    can leave behind, and the cases below pin the ORDER they are consulted in —
    the seam a reviewer of this diff called unverified.

    What `TimeoutExpired.output` actually holds for a killed child is not
    asserted anywhere here, deliberately: the two measurements of it taken on this
    box disagreed (`_tail`'s docstring names both), and a test that predicted it
    would be a claim about CPython rather than about this module. `_run_selection`
    is written to work whichever it turns out to be, and that is what the case
    table proves.

    The point beside it is not that a timeout is reported (the old code did that)
    but what it reports: the three real rows said only `timed out after 300s`,
    which cannot be told apart from a hang by anyone reading the ledger.
    """
    import signal
    import subprocess as SP

    held = "collected 7065 items\n.... GUARD-IS-HANGING prose 4, script 4\n"

    class KilledController:
        """The run's controller, still alive when the budget gives up on it.

        `carries` is what the exception hands back, `drain` what the post-reap
        `communicate` does — the two things a killed child can and must not be
        assumed to agree about.
        """

        pid = 4242          # nothing owns this pid; `killpg` is patched below
        returncode = None

        def __init__(self, carries=(None, None), drain=(None, None)) -> None:
            self.carries, self.drain = carries, drain
            self.communicates = 0

        def communicate(self, timeout=None):
            self.communicates += 1
            if self.communicates == 1:
                raise SP.TimeoutExpired(["pytest"], timeout,
                                        output=self.carries[0], stderr=self.carries[1])
            return self.drain          # what the drain after the reap takes back

        def wait(self, timeout=None) -> int:
            return -9

        def kill(self) -> None:
            pass

    signalled: list[int] = []
    monkeypatch.setattr(VG.os, "killpg", lambda pgid, sig: signalled.append(sig))

    def kill(carries=(None, None), drain=(None, None)) -> dict:
        child = KilledController(carries, drain)
        monkeypatch.setattr(VG.subprocess, "Popen", lambda cmd, **kw: child)
        out = VG._run_selection(Path(sys.executable), tmp_path,
                                ["tests/test_a.py", "tests/test_b.py"],
                                tmp_path / "vault", tmp_path / "data", None, 42.0)
        out["communicates"] = child.communicates
        return out

    r = kill(drain=(held, ""))
    assert r["ran"] == 0
    # The denominator and the cost, in the note itself: "over 2 vault-reading
    # file(s)" and the seconds it was given are what a future reader needs to tell
    # a hang from a selection that simply does not fit the budget.
    assert r["files"] == 2 and isinstance(r["seconds"], float)
    assert "over 2 vault-reading file" in r["note"], r["note"]
    assert "the 42s it was given" in r["note"], r["note"]
    assert "timed out after" in r["note"], r["note"]
    # The tail is the child's bytes, not a placeholder: this is the half the old
    # code failed, whose timeout branch returned `"excerpt": ""` unconditionally.
    assert "GUARD-IS-HANGING" in r["excerpt"], r
    assert "GUARD-IS-HANGING" in r["note"], r["note"]
    # The run was given up on by GROUP, and reaped: SIGTERM for the grace, SIGKILL
    # for the certainty, and a second `communicate` that ends the pipes and takes
    # the controller out of the process table. `test_a_killed_parallel_run_leaves_
    # no_worker_of_its_scratch_tree_alive` is the real-children witness of the same
    # rule; this half is the deterministic order.
    assert signalled == [signal.SIGTERM, signal.SIGKILL], signalled
    assert r["communicates"] == 2, "the killed child was left unreaped"
    # A clean reap adds nothing to the note: only a survivor is worth reporting.
    assert "; " not in r["note"], r["note"]

    # The seam above only shows the LAST channel winning, because that case had
    # nothing anywhere else. Which of the four the code consults first is the other
    # half of "where did this tail come from", and each row below is a killed child
    # that could have supplied the note from more than one place. The order is
    # `_run_selection`'s, and the bytes row is why `_tail` decodes: an exception
    # built by a bytes-mode pipe hands over `bytes` even when the reader wanted text.
    for carries, drain, want in (
            (("FROM-EXC-OUTPUT", "FROM-EXC-STDERR"),
             ("FROM-DRAIN-OUT", "FROM-DRAIN-ERR"), "FROM-EXC-OUTPUT"),
            ((None, "FROM-EXC-STDERR"),
             ("FROM-DRAIN-OUT", "FROM-DRAIN-ERR"), "FROM-EXC-STDERR"),
            ((None, None), ("FROM-DRAIN-OUT", "FROM-DRAIN-ERR"), "FROM-DRAIN-OUT"),
            ((None, None), (None, "FROM-DRAIN-ERR"), "FROM-DRAIN-ERR"),
            ((b"FROM-EXC-BYTES", None), (None, None), "FROM-EXC-BYTES"),
    ):
        got = kill(carries, drain)
        assert want in got["note"], (carries, drain, got["note"])
        assert want in got["excerpt"], (carries, drain, got["excerpt"])
    # And a killed child that left nothing anywhere says so, rather than being
    # reported as if a tail had been read and found empty.
    empty = kill()
    assert empty["excerpt"] == "" and "no output captured" in empty["note"], empty["note"]


def test_a_budget_that_cannot_hold_a_run_reports_it_before_starting_one(
        vault, guard_tree, probed):
    """Clause 1's other half: a wait is never charged to a run that cannot finish.

    One second of total budget, which is less than the five a pytest child needs to
    import and report. The probe must say that up front instead of starting a run
    whose kill is certain — and say it in a sentence that names the budget, the
    seconds left and the size of the selection, which is the same self-explaining
    rule clause 2 asks of a timeout.
    """
    _prose(vault, "---\nname: foo\n---\nstores: 4\n", commit=True)
    probed(guard_tree, vault, timeout=1.0)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\nReworded under a tight budget.\n")
    head = _head(vault)
    out = V.land(["skills/foo/SKILL.md"], "#2042 no room for a run", item_id=None)
    assert out["commit"], "a probe with no room must not stop the land"
    assert _head(vault) != head
    row = _events("vault_land")[0]["guards"]
    assert row["state"] == "skipped" and row["refuse"] is False
    assert "no run fits" in row["reason"], row
    assert "1 vault-reading file" in row["reason"], row
    assert row["seconds"] < VG.MIN_RUN_SECONDS, f"the rail spoke after {row['seconds']}s"
    assert "candidate" not in row, "no run started, so no run may be reported"


def test_a_probe_that_hangs_states_its_seconds_and_still_lands(vault, tmp_path, probed):
    """Clauses 2 and 3 together, on the path the three real rows died on.

    End to end this time, with a guard that really hangs and a budget short enough
    to kill it. What the ledger gets: a `skipped` (clause 3 — a probe that answers
    nothing is never a silent pass), the seconds the child was alive, the size of
    the selection it was running, and the whole-probe seconds beside the queue for
    the gate's tests slot. The land still goes through: the #2036 rule is that a
    non-answer does not hold a landing hostage.
    """
    tree = make_guard_tree(tmp_path / "hanging-tree", src=GUARD_SRC_HANGS)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n", commit=True)   # red at vault HEAD
    # 12 s, and the node's own overrun bound below is written against 12 s. Halving this
    # figure while leaving that bound at `<= 12.0 + grace` would leave the node asserting
    # a deadline the probe was never given, and the ~4 s the comment below records as
    # lost to prep was measured against this one.
    probed(tree, vault, timeout=12.0)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n\nReworded while the probe hangs.\n")
    head = _head(vault)
    out = V.land(["skills/foo/SKILL.md"], "#2042 the probe hangs", item_id=None)
    assert out["commit"] and _head(vault) != head
    row = _events("vault_land")[0]["guards"]
    assert row["state"] == "skipped" and row["refuse"] is False
    assert row["candidate"] == {"ran": 0, "failed": 0,
                                "seconds": row["candidate"]["seconds"], "files": 1}
    # #2046: the new keys are ROW-level, so the per-run block #2042 shaped keeps
    # exactly its four keys — this is the pin that says so rather than leaving it to
    # the dict equality above, which a stray fifth key inside `candidate` would not
    # catch only if it happened to equal the placeholder. And the row above now
    # states the worker count the hung run was launched with, which is what made
    # this row unreadable before: `ran: 0` with no witness of the parallelism.
    assert set(row["candidate"]) == {"ran", "failed", "seconds", "files"}, row["candidate"]
    # `> 1` and not an equality: this box's count is `automod.gate.test_workers`, a
    # key this node does not own, and reading it through the gate's accessor here
    # perturbs the module state its neighbours in the same xdist worker monkeypatch.
    # What the row must prove is that a hung run's row states a PARALLEL count; the
    # exact value is pinned by the node that patches the worker decision.
    assert row["workers"] > 1, row
    assert "parallel_retry" not in row, "no re-ask ran, so the row may not imply one"
    assert "answered nothing" in row["reason"] and "timed out after" in row["reason"]
    assert "over 1 vault-reading file" in row["reason"], row["reason"]
    # The child spent real seconds and was then killed for spending them: that is
    # the difference between "the run was slow" and "the budget was already gone",
    # which is the ruling #2042 leaves to the owed-check job and which the old row
    # could not support either way. The floor is the arithmetic one, not a guess at
    # how much of the 12 s is left: `run_budget()` refuses to start a run under
    # `MIN_RUN_SECONDS`, so a run that started had at least that much and a run that
    # timed out spent all of it. The first cut of this line asked for >= 8.0 and
    # failed under the gate's own `-n 8` (`seconds: 7.9`): the worktree, the mirror
    # and — since #2044 — the interpreter boot of the `import xdist` probe all come
    # out of the same deadline before the child is handed what is left. Asserting a
    # fixed share of the budget would make this node measure the box's load; the
    # rail's own floor measures the code.
    assert row["candidate"]["seconds"] >= VG.MIN_RUN_SECONDS, row["candidate"]
    assert row["seconds"] >= row["candidate"]["seconds"], row
    # What the rail promises about the queue is that it is REPORTED and that the
    # probe stays inside its own deadline (plus the bounded reap), not that the wait
    # is short. Two reasons not to bound the length here. The measured one: the `-n
    # 8` run that broke the previous line lost ~4 s of this node's 12 s BEFORE the
    # child was spawned (`seconds: 7.9`), and a bound on what the child gets is a
    # bound on what the box let the probe prepare. The structural one: the tests lock
    # is one real path (`S.GATE_TESTS_LOCK_PATH`, printed from `scripts.automod.state`
    # on 2026-10-02, not a per-test file), and a sibling node in this very file —
    # `test_the_probe_waits_for_the_gate_tests_slot_before_it_starts_a_child` — holds
    # it for eight seconds from a timer thread, so under `-n 8` how long this probe
    # may queue is decided by which worker got there first. The queue's cost is on
    # the row beside the run's, which is the half #2042 actually asked for.
    assert row["seconds"] <= 12.0 + VG.GROUP_TERM_GRACE_S + VG.REAP_DRAIN_S, (
        f"the probe overran its own 12s deadline by more than the bounded reap: "
        f"{row['seconds']}s, lock_wait_s={row.get('lock_wait_s')}")


def test_the_probe_waits_for_the_gate_tests_slot_before_it_starts_a_child(
        vault, guard_tree, probed, tmp_path):
    """Clause 1: the probe's pytest never runs alongside a gate `tests` rung.

    Timed from outside the probe, on the child's own spawn time: the interpreter it
    is handed is a one-line wrapper that touches a file and execs. Uncontended the
    child is spawned at once — the queue must not cost anything when the lock is
    free, or this fix would have traded a timeout for a stall. Contended, with the
    gate's own tests lock held here and released from a timer thread, the child may
    not exist before the release: the 300 s starts counting after the slot, not
    during the wait, which is the arithmetic that made all three real probes
    non-answers.
    """
    import threading
    started = tmp_path / "child-spawned"
    wrapper = tmp_path / "python-shim"
    wrapper.write_text(f'#!/bin/sh\n: > "{started}"\nexec {sys.executable} "$@"\n')
    wrapper.chmod(0o755)
    probed(guard_tree, vault, python=wrapper)

    _prose(vault, SKILL_AT_FOUR, commit=True)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2042 uncontended.\n")
    t0 = time.time()
    out = V.land(["skills/foo/SKILL.md"], "#2042 the slot is free", item_id=None)
    assert out["guards"]["state"] == "checked" and out["guards"]["refuse"] is False
    assert out["guards"]["candidate"]["ran"] == 1, out["guards"]
    free_spawn = started.stat().st_mtime - t0
    assert "lock_wait_s" not in out["guards"], "a probe that did not queue said it did"

    started.unlink()
    held = S.Lock(S.GATE_TESTS_LOCK_PATH, owner="test-holding-the-gate-tests-rung")
    held.acquire()
    released: list[float] = []
    timer = threading.Timer(8.0, lambda: (released.append(time.time()), held.release()))
    timer.daemon = True
    timer.start()
    try:
        _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2042 contended.\n")
        t1 = time.time()
        out2 = V.land(["skills/foo/SKILL.md"], "#2042 the slot is busy", item_id=None)
    finally:
        timer.cancel()
        held.release()
    assert out2["guards"]["state"] == "checked" and out2["guards"]["refuse"] is False
    assert out2["guards"]["candidate"]["ran"] == 1, out2["guards"]
    assert released, "the timer never fired, so the contention this node names never existed"
    contended_spawn = started.stat().st_mtime - t1
    assert started.stat().st_mtime >= released[0] - 0.05, (
        f"the child started {released[0] - started.stat().st_mtime:+.1f}s around the "
        f"release: the probe ran its selection over a gate tests rung")
    # The load-robust half of the claim, and the one the clause is actually about:
    # the same land that spawned its child after `free_spawn` s of validators and
    # mirror took `contended_spawn` s to get there, because the queue was in front
    # of it. A loaded box inflates both terms equally; it cannot inflate one alone.
    assert contended_spawn - free_spawn >= 3.0, (
        f"uncontended child at {free_spawn:.1f}s, contended at "
        f"{contended_spawn:.1f}s: the hold changed nothing")
    assert out2["guards"]["lock_wait_s"] >= 1.0, out2["guards"]


def test_the_child_is_given_the_gate_mark_object_not_a_copy_of_its_text(
        vault, guard_tree, probed, monkeypatch):
    """Clause 4: the selection invariant survives, and it survives by identity.

    Two halves, both behavioural. First the mark expression: a decoy file that
    `guard_selection()` must pick (it names `obsidian`) and that fails if pytest
    runs it is added to the tree, and the gate's own constant is then changed — not
    this file's copy of it, the attribute on `scripts.automod.gate` that
    `_gate_tools` imports. The child obeys the change, so the string in its argv
    came through the object; a retyped literal would hand the child the old text,
    run the decoy and refuse a land that agrees with the tree.

    Second the mirror, which the node below it already pins
    (`test_the_probe_judges_a_copy_so_a_writing_guard_cannot_reach_the_live_vault`):
    `LLOYD_VAULT_ROOT` names a throwaway copy, never `~/obsidian`.
    """
    import scripts.automod.gate as GATE
    (guard_tree / "tests/test_decoy.py").write_text(DECOY_SRC)
    git(guard_tree, "add", "-A")
    git(guard_tree, "commit", "-q", "-m", "a decoy the gate's marks deselect")
    assert VG.guard_selection(guard_tree) == ["tests/test_decoy.py", "tests/test_guard.py"], \
        "the decoy is not in the file set the probe runs"
    monkeypatch.setattr(GATE, "TESTS_MARK_EXPR",
                        f"{GATE.TESTS_MARK_EXPR} and not probed_decoy")
    _prose(vault, SKILL_AT_FOUR, commit=True)         # the prose agrees: nothing to refuse
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2042 the marks are the gate's.\n")
    out = V.land(["skills/foo/SKILL.md"], "#2042 the mark expr is the gate's object",
                 item_id=None)
    cand = out["guards"]["candidate"]
    assert cand["ran"] == 1 and cand["failed"] == 0, (
        f"the decoy ran, so the child was not handed the gate's mark object: {cand}")
    assert cand["files"] == 2, f"the selection is not guard_selection()'s file set: {cand}"
    assert out["guards"]["refuse"] is False


def test_the_probe_timeout_witness_is_the_three_rows_the_item_quotes():
    """#2042's premise, re-derived from bytes a reader can hold in their hands.

    Every figure the item states about its own witness is recomputed here: three
    `vault_land` rows after #2036 shipped, each `guards.state == "skipped"`,
    `refuse` false and `candidate.ran == 0`, each reason the same 300-second
    non-answer, every one a real item-bound land that went through unjudged. The
    rows deliberately carry no `seconds` and no `excerpt`: that absence is the
    blindness the item filed, and a witness that grew the new fields would stop
    being evidence of it.

    The row-count figure the item asks to be reproduced comes from the same committed
    bytes that command read, and is pinned to the 28678 the item quotes — but read out of
    the vault's history at `4bc93177`, not out of `backlog/data/promotions.jsonl` on disk.
    #2050 owed 5 retired that working-tree copy (a refresh costs ~7.7 MB of permanent
    vault-git history on a 110 MB `.git` with no remote, and #2043's 14-day window means
    the sweep rewrites the very ledger the copy was cut from, so a prefix-compare against it
    was going to stop being askable whatever this node did), and #2054 re-aimed this node at
    the commit instead. Those bytes hold 453 `vault_land` rows and none of them
    post-dates the ship — which is why the three rows this report quotes are committed as
    their own extract, the way #2040 committed its review rows, instead of being looked for
    inside the ledger.

    Two things about that ordering are asserted rather than recited, because the prose
    above is the rotting kind of claim if anything is: the row count and the `vault_land`
    count are taken from ONE read of ONE blob, so they cannot describe two ledgers; and the
    anti-marking assert runs over both generations of committed bytes this item has — the
    453 `vault_land` rows of the frozen ledger, and the three rows of #1975's extract,
    whose newest is the very commit being read here. Both sets are pre-#2036 and so carry
    no `guards` key at all. The three rows this node is about are the opposite: they carry
    `guards`, and `state == "skipped"` inside it, and that is the blindness, which is why
    they are an extract of their own and are asserted above rather than below.

    As #2040's witness node records, no digest is written down as a literal here: a
    bare hex token in a grader note is validated as a commit of the tree under
    review, so identity is pinned as bytes to re-measure and a digest COMPARED
    between the two copies.
    """
    import hashlib
    import json
    import scripts.automod.review as RV
    import test_retention_sweep as RS

    raw = WITNESS_2042.read_bytes()
    rows = [json.loads(l) for l in raw.decode("utf-8").splitlines() if l.strip()]
    assert [r["event"] for r in rows] == ["vault_land"] * 3
    assert [r["item_id"] for r in rows] == [2040, 2027, 2038]
    assert [r["created_at"] for r in rows] == ["2026-10-01T23:26:32Z",
                                               "2026-10-01T23:36:50Z",
                                               "2026-10-02T01:03:30Z"]
    assert all(r["created_at"] >= "2026-10-01T22:41:51Z" for r in rows), \
        "a row predates #2036's ship, so the probe could not have been armed"
    assert [r["ok"] for r in rows] == [True, True, True], "these lands went through"
    for r in rows:
        g = r["guards"]
        assert g["state"] == "skipped" and g["refuse"] is False
        assert g["candidate"] == {"ran": 0, "failed": 0}, r["item_id"]
        assert g["reason"] == ("the proposed-vault run answered nothing: "
                               "timed out after 300s"), r["item_id"]
        assert "seconds" not in g and "excerpt" not in g, (
            f"#2040's row grew the fields #2042 is filing the absence of: item "
            f"{r['item_id']} is no longer the witness")

    for vault in RV.REVIEW_EVIDENCE_ROOTS:
        if not vault.is_dir():
            continue
        durable = vault / WITNESS_2042_VAULT_PATH
        assert durable.is_file(), f"the durable copy is not on the vault's main: {durable}"
        assert len([l for l in durable.read_text().splitlines() if l.strip()]) == 3
        assert hashlib.sha256(durable.read_bytes()).hexdigest() == \
            hashlib.sha256(raw).hexdigest(), "the two copies diverged"
        # One read of one blob, and both figures come off it: a line count taken from the
        # commit and a `vault_land` count taken from somewhere else would be two numbers
        # about two ledgers, which is the defect this node's own history is full of.
        raw_ledger = RS._blob_at(vault, LEDGER_WITNESS_COMMIT, LEDGER_WITNESS_PATH)
        lines = raw_ledger.splitlines()
        assert len(lines) == WITNESS_LEDGER_LINES, (
            f"`git show {LEDGER_WITNESS_COMMIT}:{LEDGER_WITNESS_PATH} | wc -l` is "
            f"{len(lines)}, not the {WITNESS_LEDGER_LINES} the item quotes. The copy this "
            "figure was measured on is retired, so the commit is where it lives: a move "
            "here means both this node and test_retention_sweep's pin of it need the new "
            "number, and the named commit needs re-picking with them")
        vl = [json.loads(ln) for ln in lines if b'"vault_land"' in ln]
        assert len(vl) == WITNESS_LEDGER_VAULT_LAND_ROWS, (
            f"the frozen ledger holds {len(vl)} `vault_land` rows, not "
            f"{WITNESS_LEDGER_VAULT_LAND_ROWS}: the bytes at "
            f"{LEDGER_WITNESS_COMMIT} are not the copy the extract below was cut from")
        assert all("guards" not in r for r in vl), (
            f"a `vault_land` row at {LEDGER_WITNESS_COMMIT} carries a `guards` key, so the "
            "frozen ledger now holds post-#2036 rows and the extract above is no longer the "
            "only witness of the blindness #2042 filed")
        # The same anti-marking fact over the other committed extract this item has: #1975's
        # three `vault_land` rows. The property is that a land before #2036's guard existed
        # wrote no marking AT ALL — #2036's premise, and the reason this node's own three rows
        # carry `guards` and these do not.
        markless = [json.loads(l) for l in WITNESS.read_text().splitlines() if l.strip()]
        assert len(markless) == 3, f"#1975's extract is {len(markless)} rows, not 3"
        assert all("guards" not in r for r in markless), (
            "#1975's extract grew a `guards` key, so it is no longer the pre-#2036 "
            "generation this node's anti-marking claim rests on")

        # The relation between the two committed witnesses, and it is NOT containment. The
        # copy is refreshed from the live ledger BEFORE the land appends its own row, so a
        # copy committed by a land can never contain the row for that land: #1975's first land
        # is in these bytes, its own final row is not. That lag is the exact mechanism #2042
        # is the report of — a `vault_land` row invisible to the guard that was supposed to
        # see it — and it is why the three rows this node is about are committed as an extract
        # rather than looked for in the copy. A reader who assumed containment would run the
        # lookup, find nothing, and conclude the land never happened.
        frozen_commits = {r.get("commit") for r in vl}
        assert markless[0]["commit"] in frozen_commits, (
            f"the first of #1975's lands ({markless[0]['commit'][:8]}) is not a `vault_land` "
            "row of the copy that land refreshed, so the copy and the extract are not the "
            "same ledger and one of the two figures above is about a file nobody is citing")
        assert markless[-1]["commit"] not in frozen_commits, (
            f"the copy committed at {LEDGER_WITNESS_COMMIT} now contains the row for that same "
            "land, which the refresh order cannot produce — the copy is cut from the ledger "
            "before the land appends its row. If this ever passes, the lag described above has "
            "stopped being real and committing an extract was not necessary")


# --------------------------------------------------------------------------- #
#  #2054 clause 5: after the retire, nothing under tests/ or scripts/ opens the
#  promotions mirror as a file; the only surviving mentions are the tmp-vault
#  stand-ins, the two history-path constants, and prose that names a commit.
#
#  Why this is a node and not the proving command: `git grep -n
#  'backlog/data/promotions.jsonl' -- tests scripts` is a LIST, and a list is only
#  an acceptance test if something says which entries are allowed and why. Every
#  one of the four surviving code lines names the path to a `git show` argument or
#  to a tmp vault the node itself built; the moment anyone writes a line that
#  joins it onto `vault_root()` or opens it, the string's neighbours change, and
#  this node is what reddens. The mirror is a 33 MB file whose working-tree copy
#  #2050 owed 5 retired, so a fresh reader is not untidy — it is the cost paid
#  again, plus a figure that stops being reproducible the day task 79 rewrites the
#  live ledger (#2043's window).
# --------------------------------------------------------------------------- #

#: The ways a mention of a path stops being a citation and becomes a READ: the literal
#: joined onto a resolved root, or the file opened. Each is checked on the line that holds
#: the path, which is where a reader has to spell its root or its call.
_MIRROR_READER_MARKS = ("read_text", "read_bytes", "open(", "vault_root(", "unlink(",
                        "write_text", "write_bytes", '"backlog" / "data"',
                        "'backlog' / 'data'", ".readlines", ".readline(")

#: The files permitted to name the retired mirror at all, and what each one's mention is.
#: A NEW file appearing here is the event this node is for: it means somebody started
#: talking about the retired copy again. The list is deliberately about WHERE a mention may
#: live and not about line counts, because the counts move with every comment edit while the
#: set of readers is the property the clause is stated over.
_MIRROR_MENTION_FILES = {
    "scripts/automod/vault_guards.py":
        "the agreement probe's docstring naming the copy as the pinned-witness shape an "
        "acknowledgement was written for (#2049's mechanism text). #2064 re-timed it: it now "
        "says the copy is RETIRED and the excuse stands for any pinned witness whose test file "
        "names the path, which "
        "test_the_agreement_excuse_text_says_the_copy_is_retired_not_current pins",
    "scripts/groundskeeper/retention-sweep.py":
        "the store-13 paragraph, whose figures #2054 re-aimed at vault commit "
        f"{LEDGER_WITNESS_COMMIT} and whose retire that paragraph records",
    "tests/fixtures/promotions_vault_land_rows_2026-10-01-item1975.jsonl":
        "a `vault_land` row recording the land that wrote the copy: the ledger's own history, "
        "which is the reason the path cannot be erased from the repository",
    "tests/test_failure_ledger_witness.py":
        "prose in #2178's node naming the path #2175 clause 5 sent its extract to, which is "
        "the fact the node is about. No reader: the file's first node is the one that keeps "
        "the working-tree path empty, and the bytes it checks are at a dated name",
    "tests/test_automod_hardening.py":
        "ACK_MIRROR, a string the ack-rail nodes pass to a lander they have all replaced",
    "tests/test_automod_vault_round.py":
        "this file: the history-path constant, the #2049 MIRROR_PATH stand-in, and prose "
        "about the retire",
    "tests/test_retention_sweep.py":
        "test_retention_sweep: its history-path constant and the prose of the nodes #2054 "
        "re-cut",
    "tests/test_vault_sync_refusals.py":
        "the #1903 generation's citations — 10,917,874 bytes at vault 0d96fdb0 — and the "
        "transport file-type claim about that file",
}


def test_no_reader_under_tests_or_scripts_opens_the_retired_mirror():
    """#2054 clause 5, pinned as four questions instead of a list someone reviewed.

    The clause's own instrument is `git grep -n 'backlog/data/promotions.jsonl' -- tests
    scripts`, and this node runs the same walk over `git ls-files` (tracked files, both
    trees, so a file no test imports cannot hide in it). A grep is only an acceptance test
    once something decides which lines are admissible, so every hit is asked:

    1. Does the file of the hit belong to the set permitted to mention the path at all? A
       new file is somebody resuming the copy's career, and it is refused by name.
    2. Does the line READ it — the literal joined onto a resolved vault root, or the file
       opened? That is the clause, and it is refused outright.
    3. Are there hits at all? A scan that finds none has stopped checking, which is the
       failure mode of every absence test this loop has written: the pattern was wrong, or
       the citations it protects were deleted, and the node reports green either way.
    4. Do the tmp-vault stand-ins survive, in the files that own them? Getting a clean grep
       by deleting `MIRROR_PATH` and `ACK_MIRROR` would produce a green clause 5 by removing
       the only tests of the agreement probe's refusal of an unacknowledged pinned witness —
       the rail #2049 built and #2054's owed delete may have to be `--ack`'d through.

    The surviving mentions are citations by construction: `git show <sha>:<path>` arguments
    (which read the object store, not the working tree), two string constants handed to
    `git show`, two stand-ins rooted in a tmp vault each node builds itself, and prose that
    names a commit or records the retire.
    """
    import subprocess as SP

    root = repo()
    listed = SP.run(["git", "-C", str(root), "ls-files", "--", "tests", "scripts"],
                    capture_output=True, text=True, check=True).stdout.splitlines()
    hits: list[tuple[str, int, str]] = []
    for rel in listed:
        p = root / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue                       # binary: a path inside it is data, not a reader
        for n, line in enumerate(text.splitlines(), 1):
            if "backlog/data/promotions.jsonl" in line:
                hits.append((rel, n, line.strip()))

    assert hits, (
        "no tracked file under tests/ or scripts/ names `backlog/data/promotions.jsonl`, so "
        "this node is checking nothing. The retired-history citations are what it protects "
        "(#1903's 10,917,874 bytes at vault 0d96fdb0, the two `git show` path constants, the "
        "tmp-vault stand-ins); if they have been deleted the clause-5 grep is green for the "
        "wrong reason")

    from_new_files = sorted({rel for rel, _, _ in hits} - set(_MIRROR_MENTION_FILES))
    assert not from_new_files, (
        f"these files name the retired promotions mirror and are not in the permitted set: "
        f"{from_new_files}. Every file that may mention "
        "`backlog/data/promotions.jsonl` is listed with its reason in `_MIRROR_MENTION_FILES` "
        "— if this is a legitimate new citation, add the file and say what its mention is; if "
        "it is a reader, the figures belong at vault commit "
        f"{LEDGER_WITNESS_COMMIT}, read with `git show`")

    readers = [(rel, n, line) for rel, n, line in hits
               if any(mark in line for mark in _MIRROR_READER_MARKS)]
    assert not readers, (
        "these lines open or root the retired promotions mirror instead of citing it: "
        f"{readers}. The working-tree copy is retired (#2050 owed 5) and the figures live in "
        "the vault's history; a file-level reader re-buys the 33 MB copy and pins a number "
        "the sweep rewrites, which is what #2043's window guarantees")

    hardening = (root / "tests/test_automod_hardening.py").read_text(encoding="utf-8")
    this_file = Path(__file__).read_text(encoding="utf-8")
    assert 'ACK_MIRROR = "backlog/data/promotions.jsonl"' in hardening, (
        "test_automod_hardening's ACK_MIRROR stand-in is gone, so the ack rail's "
        "pinned-witness nodes no longer exist to be run")
    assert 'MIRROR_PATH = "backlog/data/promotions.jsonl"' in this_file, (
        "this file's MIRROR_PATH stand-in is gone, so the agreement probe's refusal of an "
        "unacknowledged pinned witness — #2049's subject — is no longer tested")
    print(f"clause 5: {len(hits)} mentions in {len({h[0] for h in hits})} files, "
          f"{len(readers)} of them readers, none outside the permitted set")


def test_the_agreement_excuse_text_says_the_copy_is_retired_not_current():
    """#2064 clause 4: the excuse's own text must not still describe the mirror as live.

    `agreement()`'s docstring is the only description of when an ack is legitimate, and it said
    the 2026-10 arrangement in the present tense: "`backlog/data/promotions.jsonl` is a copy of
    the live promotions ledger, `tests/test_retention_sweep.py` pins figures measured FROM that
    copy, and no ordering lets both move together". #2054 moved every reader to the blob in the
    vault's history and #2064 deletes the file, so the paragraph is read AFTER the thing it
    describes in the present tense has gone — and a false mechanism note in the module that
    IMPLEMENTS the excuse is worse than no note, because it teaches the next round that
    re-committing a 33,113,707-byte mirror is what an ack is for. The price of re-timing it is
    the `drill` rung's live rollback drill, since `scripts/automod/**` is in `PROTECTED_GLOBS`
    (`scripts/automod/spec.py`); the item rules that worth paying rather than leaving the lie.

    Pinned on the docstring of the IMPORTED function, not a re-read of the file: `agreement` is
    the probe that enforces the ack rule, so certifying a second copy of the text would let the
    shipped module say something different from what this node passes.

    Non-vacuity runs both ways. The paragraph must still NAME the path, or every absence assert
    below would be satisfied by deleting the example wholesale — which is the shape of green
    this loop has been burned by before. And the stale wording is checked against a control
    string that still carries it, so a marker that had silently stopped matching anything is
    caught here rather than passing forever.
    """
    import inspect

    flat = " ".join((inspect.getdoc(VG.agreement) or "").split())

    assert "backlog/data/promotions.jsonl" in flat, (
        "the agreement docstring no longer names the pinned-witness path at all, so each "
        "assert below would pass on a paragraph that says nothing about the excuse — the "
        "#2049 shape has to stay the worked example, in past tense")

    # The present-tense claims, exactly as #2054 left them, and a control that still says them.
    STALE = ("`backlog/data/promotions.jsonl` is a copy of the live promotions ledger, "
             "`tests/test_retention_sweep.py` pins figures measured FROM that copy, "
             "and no ordering lets both move together")
    STALE_IS = "is a copy of the live promotions"
    STALE_NOW = "no ordering lets both move together"
    assert STALE_IS in STALE and STALE_NOW in STALE, (
        "the control paragraph no longer carries the present-tense claims this node refuses, "
        f"so `{STALE_IS!r}` / `{STALE_NOW!r}` match nothing and the absence asserts below are "
        "green by construction")
    assert STALE_IS not in flat, (
        f"the agreement docstring still says the promotions mirror `{STALE_IS}` ledger. The "
        "working-tree copy is retired (#2054's readers, #2064's delete); a note claiming it is "
        "there invites a round to re-commit it, which is the cost clause 5 of #2054 exists to "
        "keep paid")
    assert STALE_NOW not in flat, (
        f"the docstring still claims `{STALE_NOW}` in the present tense. That deadlock was the "
        "#2047 arrangement; with the copy gone the ordering problem is historical, and prose "
        "that says otherwise is a reason to reach for an ack that is no longer needed")

    # The re-timing, positively: retired, attributed, and generalised over any pinned witness.
    assert "was then a rolling copy of the live promotions ledger" in flat, (
        "the paragraph no longer tells the #2047 story in the past tense, so a reader cannot "
        "tell what the excuse was written for — the history is the point of naming it")
    assert "RETIRED" in flat, (
        "the docstring does not say the copy is retired, which is the sentence a round "
        "considering an ack actually needs")
    assert "#2054" in flat and "#2064" in flat, (
        "the retirement is unattributed: the reader has no way to find the round that moved "
        "the readers and the round that deleted the file")
    assert ("any vault path whose pinned witness the same change is re-deriving" in flat
            and "nodes whose own test file names that file" in flat), (
        "the excuse is no longer stated as standing for ANY pinned witness whose own test file "
        "names the path. The mechanism text is what makes the rail reusable after this "
        "particular path is gone; narrowed to one dead path it becomes an artefact")


# --------------------------------------------------------------------------- #
#  #2044: the proposed-vault run goes out on pytest-xdist, and a failure that
#  only parallelism caused is re-asked serially before it can refuse anything.
#
#  Why: `PROBE_TIMEOUT_SECONDS` is 300 s and the production selection is 196
#  files / ~7,000 nodes, which #2044 puts at ~735 s run serially (its `[34%]`-at
#  250 s progress line — the figure `SERIAL_SELECTION_COST_S` carries and labels
#  there as a claim nobody re-ran, corroborated in order by the gate's own ~600 s
#  for a ~5,900-node suite at `gate.py:1792-1796`) — so every one of the
#  five real probes the promotion ledger ever recorded came back
#  `state=skipped ran=0 "timed out after 300s"`, and the #2036 guard has never
#  once judged a land. The gate stopped paying that cost on its own `tests` rung
#  at `gate.py:1842` (~600 s serial → ~76 s on 8 xdist workers). What that fix
#  also had to bring is the re-ask: eight workers make load, and a node that
#  loses under load is a fact about the box during the run, not about the prose
#  being landed (`gate.py:1798-1806` records the gate learning this the hard
#  way). These nodes pin both halves.
# --------------------------------------------------------------------------- #

#: A vault-reading guard that loses ONLY under a parallel run, asked two ways
#: because the first cut of this file was refused at review for asking it one.
#: `request.config.workerinput` is pytest-xdist's own documented "am I a worker"
#: handle and exists in no other run; `PYTEST_XDIST_WORKER` is what xdist writes
#: into each worker (`xdist/remote.py:417` at 3.8.0). The env var is only a
#: faithful signal once `_run_selection` strips the OUTER run's identity
#: (`PYTEST_CHILD_ENV_DROP`) — and it was not when this guard was first written:
#: the suite runs on 8 xdist workers, so the worker executing the probe leaked its
#: `gw3` into a child the probe had asked to run serially, the re-ask inherited the
#: flake it exists to clear, and the node below went red under `-n` for a reason
#: that had nothing to do with the code. Both signals, so the guard says what it
#: means whichever of the two moves, with the same shape as the gate's recorded
#: flaker: green serially, red on any worker.
GUARD_SRC_FLAKES = '''"""A vault-reading guard that loses only when the selection runs parallel."""
import os
from pathlib import Path


def test_a_guard_that_flakes_only_under_parallelism(request):
    v = Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))
    assert (v / "skills" / "foo" / "SKILL.md").exists()
    assert not hasattr(request.config, "workerinput"), (
        "lost in an xdist worker process, not under this land")
    assert not os.environ.get("PYTEST_XDIST_WORKER"), (
        "lost under a parallel run, not under this land")
'''

FLAKER_NODE = "tests/test_flaker.py::test_a_guard_that_flakes_only_under_parallelism"
COUNT_NODE = "tests/test_guard.py::test_the_prose_states_the_count_the_script_prints"


def _two_workers(monkeypatch, n: int = 2) -> list:
    """Pin the worker count the probe reads, without touching `config.yaml`.

    `config.yaml` is a path the loop may never write, and the clause is that the
    probe reads the count through the gate's own accessor — so the patch goes on
    the accessor, which is also the only way to hold a test to two workers instead
    of eight.

    The literal `("test_workers", 1)` is the pin, and it is inside the patched
    accessor rather than beside it because of the failure this guards: a probe that
    asked `_gate_cfg` for any other spelling — `test_worker_count`, or with a
    default of 8 — gets the REAL config's answer for a key nobody reads, which for
    a missing key is its default, which is 1, which serialises the selection and
    skips every land with the entire suite green. Handing `n` to whoever asked for
    whatever they asked for is precisely the lie that would let that pass. So this
    answers only the exact key-and-default #2044 names, and delegates anything else
    to the real accessor, where a wrong key lands on the box's real 8 and the
    caller's `workers == 2` assertion goes red at once. The returned list records
    every ask, which one node reads to name the spelling in its failure output.
    """
    import scripts.automod.gate as GATE

    asks: list[tuple] = []
    real = GATE._gate_cfg

    def accessor(key, default):
        asks.append((key, default))
        if key == "test_workers" and default == 1:
            return n
        return real(key, default)

    monkeypatch.setattr(GATE, "_gate_cfg", accessor)
    return asks


def _add_flaker(tree) -> None:
    """Add `GUARD_SRC_FLAKES` to a guard tree as its second vault-reading file."""
    (tree / "tests/test_flaker.py").write_text(GUARD_SRC_FLAKES)
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "a guard that loses only under parallelism")


def _probe(tree, vault, tmp_path, *, paths=("skills/foo/SKILL.md",), **kw) -> dict:
    """One real `agreement` call, the same one `land()` makes, report in hand.

    `land()` hands the projection in `_guards_row` to the ledger and keeps only
    some keys; the clauses below are about the report itself, so they are read
    from the source rather than from what the row projection chose to carry.
    """
    return VG.agreement(paths=list(paths), live_root=tree, live_vault=vault,
                        python=Path(sys.executable),
                        scratch_parent=tmp_path / "probe-scratch", **kw)


def test_the_proposed_vault_run_gets_the_gates_worker_count_on_its_argv(monkeypatch, tmp_path):
    """Clause 1 and clause 3's env half, at the boundary the child is spawned over.

    `subprocess.Popen` is recorded, not written out of the picture, so what is
    asserted is the command line, the environment and the spawn flags the probe
    actually hands pytest — the ones `grep -n '"-n"'` in the item's check is a
    proxy for. The mark expression is asserted beside the flags because both live
    in the same list and a reordering that pushed the files ahead of `-m` would
    silently change the selection. `start_new_session` is asserted here for the
    same reason it exists: without it the group kill in `_reap_group` has no group
    of its own to kill, and it is a kwarg, so nothing on the argv would show it.

    Since #5138 the vault is asserted across this boundary only through the
    documented name-or-home route, never as a literal path in the child's value: the
    draw's `HOME` is derived FROM the vault it is shown, so the exported name is empty
    for this child, and a non-empty literal there is the second answer that made the
    #5138 family red.
    """
    import scripts.automod.gate as GATE

    cmds: list[list[str]] = []
    envs: list[dict] = []
    flags: list[dict] = []

    class OnePassRun:
        """A controller that answers immediately with a one-node summary."""

        pid = 4243
        returncode = 0

        def communicate(self, timeout=None):
            return "collected 1 item\n1 passed in 0.1s\n", ""

    def record(cmd, **kw):
        cmds.append([str(c) for c in cmd])
        envs.append(dict(kw.get("env") or {}))
        flags.append(kw)
        return OnePassRun()

    monkeypatch.setattr(VG.subprocess, "Popen", record)
    r = VG._run_selection(Path(sys.executable), tmp_path, ["tests/test_guard.py"],
                          tmp_path / "vault", tmp_path / "data", None, 30.0, 3)

    pytest_cmds = [c for c in cmds if "pytest" in c]
    assert len(pytest_cmds) == 1, f"the probe launched {len(pytest_cmds)} children: {cmds}"
    argv = pytest_cmds[0]
    i = argv.index("-n")
    assert argv[i:i + 4] == ["-n", "3", "--dist", "loadfile"], argv
    marks = [i for i, t in enumerate(argv) if t == "-m"]
    assert len(marks) == 2 and argv[marks[1] + 1] == GATE.TESTS_MARK_EXPR, argv
    assert argv[-1] == "tests/test_guard.py", f"the file set moved: {argv}"
    assert argv.index("-n") < argv.index("tests/test_guard.py")
    assert r["ran"] == 1 and r["workers"] == 3, r
    assert flags[0].get("start_new_session") is True, (
        "the child has no process group of its own to kill")
    # The child inherits the process that launched the probe, which the suite runs
    # inside of, on 8 xdist workers. Its own identity has to go, or the serial
    # re-ask runs inside a leaked `gw3` and a node can be red for the outer run's
    # parallelism instead of its own — which is the bug that made this node fail
    # its first gate. EVERY name the drop list claims to strip is put into this
    # process's environment first and proven present right after the call: a name
    # the outer run never held comes back absent from the child's env whatever the
    # code does, so injecting two of four and asserting the absence of four pins two
    # of four and leaves the other two assertions vacuous.
    injected = {"PYTEST_XDIST_WORKER": "gw7",
                "PYTEST_XDIST_WORKER_COUNT": "8",
                "PYTEST_XDIST_TESTRUNUID": "c0ffee00cafe1234",
                "PYTEST_CURRENT_TEST": "outer::test"}
    for _name, _value in injected.items():
        monkeypatch.setenv(_name, _value)
    cmds.clear()
    envs.clear()
    flags.clear()
    VG._run_selection(Path(sys.executable), tmp_path, ["tests/test_guard.py"],
                      tmp_path / "vault", tmp_path / "data", None, 30.0, 3)
    assert set(injected) == set(VG.PYTEST_CHILD_ENV_DROP), (
        f"the injected set {sorted(injected)} no longer covers the drop list "
        f"{sorted(VG.PYTEST_CHILD_ENV_DROP)}, so the loop below is asserting the "
        f"absence of a name nothing ever put there")
    for _name, _value in injected.items():
        assert os.environ.get(_name) == _value, (
            f"{_name} was never in the environment the child inherits, so its "
            f"absence below would pass on an absent input")
    assert len(envs) == 1, f"the probe launched {len(envs)} children: {cmds}"
    child_env = envs[0]
    for name in VG.PYTEST_CHILD_ENV_DROP:
        assert name not in child_env, f"the outer run's {name} reached the child"
    for name, want in (("LLOYD_DATA", str(tmp_path / "data")),
                       (VG.NESTING_ENV, "1")):
        assert child_env[name] == want, child_env
    # The vault is NOT asserted here as a literal path in the child's environment, and
    # #5138 is why: `child_home` derives this draw's home FROM the vault it was shown,
    # so `<home>/obsidian` already IS that directory and `_draw_knob` hands the name
    # EMPTY instead of a second answer that would outrank a fixture's own redirected
    # `Path.home()`. What this boundary still has to guarantee is that the name is
    # PRESENT — a witness that reads it must not die on a missing key — and that the
    # documented name-or-home route reaches the draw's own vault. Where the name does
    # move the answer it is handed non-empty, pinned by
    # `test_the_vault_name_is_handed_only_when_it_moves_the_answer`.
    assert "LLOYD_VAULT_ROOT" in child_env, (
        "the probe stopped handing its draw the vault-root name at all, so every "
        "witness that reads it KeyErrors instead of resolving its corpus (#5138)")
    drawn_vault = Path(child_env["LLOYD_VAULT_ROOT"]
                       or (Path(child_env["HOME"]) / VG.HOME_VAULT_NAME))
    assert drawn_vault.resolve() == (tmp_path / "vault").resolve(), (
        f"neither route reached the draw's own vault: name="
        f"{child_env['LLOYD_VAULT_ROOT']!r}, HOME={child_env['HOME']!r}")
    # The other half of clause 3 at the same boundary: `workers=1` is a serial
    # run, and a serial run never grew these two tokens. `-n 1` is not how you
    # ask for one, because passing `-n` at all hands the run to xdist.
    cmds.clear()
    envs.clear()
    flags.clear()
    VG._run_selection(Path(sys.executable), tmp_path, ["tests/test_guard.py"],
                      tmp_path / "vault", tmp_path / "data", None, 30.0)
    assert "-n" not in cmds[0] and "--dist" not in cmds[0], cmds[0]


def test_the_two_runs_choose_their_parallelism_independently_over_real_children(
        vault, guard_tree, probed, tmp_path, monkeypatch):
    """Clauses 1 and 3, with real children: the big run parallel, the re-ask serial.

    Not a recorded argv — an actual `python -m pytest` that either accepts
    `-n 2 --dist loadfile` and reports a denominator or the node fails. What each
    run's `workers` field is is the count `_run_selection` ECHOES back from its own
    parameter, so it witnesses the count the caller asked for and the fact that a
    real child ran (`ran`) beside it — it is not by itself proof that the `-n`
    tokens reached the command line. Those two things live in the nodes beside this
    one, which is where a reviewer of this diff looked for them and was right to:
    `test_the_proposed_vault_run_gets_the_gates_worker_count_on_its_argv` pins the
    tokens on the argv (and goes red when they are removed), and
    `test_a_flaker_cannot_refuse_and_a_real_failure_still_does` is the behavioural
    witness that the proposed run really ran in parallel — its guard loses ONLY
    under an xdist scheduler, and it is red in `candidate` here and green in a
    serial run. What this node adds over both is that the SELECTION, the mark object
    and the real children all still work together end to end at `-n 2`, and that the
    pre-land run stays serial where a parallel base would corrupt the delta.

    The tree is red at both ends (prose says six stores, the script prints four,
    before and after the reword), which is the case that reaches the pre-land run:
    that run must be serial, because a parallel base could cancel a parallel
    proposed run's flake and take a real refusal down with it.
    """
    asks = _two_workers(monkeypatch)
    _prose(vault, "---\nname: foo\n---\nstores: 6\n", commit=True)   # red at vault HEAD
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 6\n\n#2044 reworded on a red tree.\n")
    rep = _probe(guard_tree, vault, tmp_path)

    # The spelling, named rather than inferred from a number that happened to match:
    # `_two_workers` answers ONLY this key-and-default pair, so a probe reading any
    # other one would have got the box's real 8 and failed below.
    assert ("test_workers", 1) in asks, (
        f"the probe never asked automod.gate._gate_cfg('test_workers', 1); it asked "
        f"{sorted(set(asks))}")
    assert rep["workers"] == 2, rep
    assert rep["candidate"]["workers"] == 2 and rep["candidate"]["ran"] == 1, rep["candidate"]
    assert rep["candidate"]["failed"] == [COUNT_NODE], rep["candidate"]
    # The serial re-ask ran, serially, over the proposed vault.
    assert rep["parallel_retry"]["workers"] == 1, rep["parallel_retry"]
    assert rep["parallel_retry"]["ran"] == 1, rep["parallel_retry"]
    assert rep["parallel_retry"]["files"] == 1, rep["parallel_retry"]
    # And the pre-land run over the failing files, also serially.
    assert rep["baseline"]["workers"] == 1, rep["baseline"]
    assert rep["baseline"]["failed"] == [COUNT_NODE], rep["baseline"]
    assert "parallel_only_failures" not in rep, rep
    assert rep["state"] == "checked" and rep["refuse"] is False, rep
    assert "pre-existing" in rep["reason"], rep["reason"]
    # #2042's arithmetic is untouched: the whole probe still costs at least the
    # runs it launched, and the queue for the gate's slot is still reported.
    assert rep["seconds"] >= (rep["candidate"]["seconds"]
                              + rep["parallel_retry"]["seconds"]
                              + rep["baseline"]["seconds"]), rep


def test_a_flaker_cannot_refuse_and_a_real_failure_still_does(
        vault, guard_tree, probed, tmp_path, monkeypatch):
    """Clauses 4 and 5 in one selection, with both kinds of failure in it.

    Two guards, one tree. The count guard is red against the vault as proposed and
    green against the vault before the land — prose said five, the tree prints four
    — which is the real case this check exists for. The flaker is red only under
    xdist, which is the load case, and the parallel run cannot tell them apart: its
    failure set names both. The serial re-ask can. So the refusal must name exactly
    the count guard, the flaker must be named as a parallel-only failure the way
    `gate.py:1861` names them, and the land must still be refused — clause 5 is
    that none of this softened the answer for a failure that is real.
    """
    _two_workers(monkeypatch)
    _add_flaker(guard_tree)
    assert len(VG.guard_selection(guard_tree)) == 2, "the flaker is not in the selection"
    _prose(vault, SKILL_AT_FOUR, commit=True)     # vault HEAD agrees with the tree
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    rep = _probe(guard_tree, vault, tmp_path)

    cand = rep["candidate"]
    assert cand["workers"] == 2 and cand["ran"] == 2, cand
    assert sorted(cand["failed"]) == sorted([COUNT_NODE, FLAKER_NODE]), cand
    assert rep["parallel_retry"]["workers"] == 1, rep["parallel_retry"]
    assert rep["parallel_retry"]["failed"] == [COUNT_NODE], rep["parallel_retry"]
    assert rep["parallel_only_failures"] == [FLAKER_NODE], rep
    assert rep["state"] == "checked" and rep["refuse"] is True, rep
    assert rep["nodes"] == [COUNT_NODE], rep["nodes"]
    # Read the other way, the same report says the re-ask is what separated them:
    # the flaker is nowhere in `nodes`, so it bought no refusal, and `excerpt` —
    # what `refusal_text` prints as the guard output — is the serial run's tail.
    assert FLAKER_NODE not in str(rep["excerpt"]), rep["excerpt"][-400:]
    assert rep["baseline"] == {"ran": 1, "failed": [], "note": rep["baseline"]["note"],
                              "seconds": rep["baseline"]["seconds"], "files": 1,
                              "workers": 1}, rep["baseline"]
    # The seam to the route itself: a real failure still blocks the commit, with
    # the flaker nowhere in the refusal a human reads.
    head = _head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "#2044 a flaker and a real one", item_id=None)
    msg = str(ei.value)
    assert COUNT_NODE in msg and "prose 5, script 4" in msg, msg
    assert FLAKER_NODE not in msg, f"a load flaker reached the refusal: {msg}"
    assert _head(vault) == head, "refused before any vault commit"


@pytest.mark.parametrize("mode", ["too-many-files", "names-no-file"], ids=["41-files", "no-file"])
def test_an_unattributable_parallel_failure_set_never_buys_a_serial_whole_selection_run(
        vault, guard_tree, probed, tmp_path, monkeypatch, mode):
    """Clause 4's second half: past the ceiling, the answer is the non-answer.

    `gate.py:1851` answers "more than `PARALLEL_RETRY_MAX_FILES` files failed" by
    re-running its whole suite serially, and for this probe that IS the ~735 s run
    the budget cannot hold — so copying the fallback would trade an honest
    `skipped` for a timeout that reports nothing, which is the exact state of all
    five real ledger rows. The child runner is stood in for with a return dict
    shaped exactly like `_run_selection`'s own, because the condition needs a
    failure set naming 41 files (or none), and the thing under test is what
    `agreement` does with it: the assertion that carries the clause is that the
    child runner was called ONCE, with the parallel count, and never again with
    the whole selection at 1 worker.
    """
    calls: list[dict] = []
    failed = ([f"tests/test_synth{i}.py::test_x" for i in range(41)]
              if mode == "too-many-files" else ["::a_failure_that_names_no_file"])

    def fake_run(python, tree, files, vroot, data, mark, budget, workers=1):
        calls.append({"files": list(files), "workers": workers, "budget": budget})
        return {"ran": 41, "failed": list(failed), "seconds": 1.0,
                "files": len(files), "workers": workers, "note": "canned run",
                "excerpt": ""}

    _two_workers(monkeypatch)
    monkeypatch.setattr(VG, "_run_selection", fake_run)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2044 an unattributable set.\n")
    rep = _probe(guard_tree, vault, tmp_path)

    assert rep["state"] == "skipped" and rep["refuse"] is False, rep
    assert rep["nodes"] == [], rep
    assert rep["parallel_failures"] == failed[:50], rep
    # Literals, not the same expressions that build the string: an assertion that
    # re-evaluates `_parallel_retry_max_files()` or `SERIAL_SELECTION_COST_S` cannot
    # fail however the reason is worded, so it would pin nothing about clause 4's
    # ceiling or about the cost the non-answer has to name.
    assert "40-file ceiling" in rep["reason"], rep["reason"]
    assert "~735s" in rep["reason"], rep["reason"]
    assert len(calls) == 1, f"a serial re-run happened after the ceiling: {calls}"
    assert calls[0]["workers"] == 2, calls[0]
    assert calls[0]["files"] == VG.guard_selection(guard_tree), calls[0]
    # And the same shape out through the route: an unattributable probe is a
    # landed land with a `skipped` row, not a refused one.
    out = V.land(["skills/foo/SKILL.md"], "#2044 an unattributable set", item_id=None)
    assert out["commit"], out
    row = out["guards"]
    assert row["state"] == "skipped" and row["refuse"] is False, row


def test_a_serial_re_ask_that_answers_buys_no_refusal_and_spends_only_its_own_share(
        vault, guard_tree, probed, tmp_path, monkeypatch):
    """Clause 4's other unanswered branch: the re-ask itself says nothing.

    The node above covers a failure set that cannot BE re-asked (41 files, or no
    file at all). This is the branch where the re-ask launches and answers nothing:
    the parallel run reports a failing node, the serial re-ask of its file times
    out. Both easy ways out are wrong. Refusing would blame the land for a node
    nothing has confirmed red at the proposed vault; falling through to the pre-land
    run would report a `checked` whose delta was computed against a failure that may
    have been load. So the answer is `skipped`, and the witness that this branch is
    not the one above is the number and shape of the child runs: the parallel
    proposed run, the serial draws of its failing file, and nothing over the pre-land
    mirror.

    It used to read "…nor a second run", and #2521 clause 1 retired that half: the
    break-after-one-null-draw rule rested on the null draw having spent the whole
    remainder ("the budget that just failed to buy one will not buy two"), which stops
    being true the moment each draw is capped at its reserved share. The second draw
    launches because the first was never allowed to take its room, and it is still not
    a refusal. The child-run shape is therefore [2, 1, 1] — one parallel run, `PROPOSED_DRAWS`
    bounded serial draws — and the pinned `parallel_retry_2` block below is the witness
    that the second draw answered nothing too rather than never having been asked.
    """
    calls: list[dict] = []

    def fake_run(python, tree, files, vroot, data, mark, budget, workers=1):
        calls.append({"files": list(files), "workers": workers})
        if workers > 1:
            return {"ran": 3, "failed": [COUNT_NODE], "seconds": 1.0,
                    "files": len(files), "workers": workers,
                    "note": "canned parallel run", "excerpt": ""}
        return {"ran": 0, "failed": [], "seconds": 1.0, "files": len(files),
                "workers": 1, "note": "canned: timed out after 1.0s", "excerpt": ""}

    _two_workers(monkeypatch)
    monkeypatch.setattr(VG, "_run_selection", fake_run)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2044 the re-ask answers nothing.\n")
    rep = _probe(guard_tree, vault, tmp_path)

    assert rep["state"] == "skipped" and rep["refuse"] is False, rep
    assert rep["nodes"] == [], rep
    assert "parallel_only_failures" not in rep, rep
    assert rep["parallel_retry"] == {"ran": 0, "failed": [], "seconds": 1.0,
                                     "files": 1, "workers": 1,
                                     "note": "canned: timed out after 1.0s"}, \
        rep["parallel_retry"]
    assert rep["parallel_retry_2"] == {"ran": 0, "failed": [], "seconds": 1.0,
                                       "files": 1, "workers": 1,
                                       "note": "canned: timed out after 1.0s"}, \
        rep["parallel_retry_2"]
    assert rep["proposed_runs"] == 0, rep
    assert "re-ask" in rep["reason"] and "answered nothing" in rep["reason"], rep["reason"]
    assert rep["candidate"]["failed"] == [COUNT_NODE], rep["candidate"]
    assert [c["workers"] for c in calls] == [2, 1, 1], (
        f"expected the parallel proposed run and the "
        f"{VG.PROPOSED_DRAWS} bounded serial draws and nothing else: {calls}")
    assert "baseline" not in rep, (
        "a pre-land run was launched off a failure nothing confirmed")


#: Every live process whose working directory is `tree`, however it was started.
#: Read out of `/proc` and not out of anything Python is tracking, because the whole
#: question is which processes the probe LOST track of. A zombie has no `cmdline`,
#: so a reaped corpse is not counted as a survivor.
def _procs_of(tree: Path) -> list[int]:
    root, procs = str(tree), []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if os.readlink(f"/proc/{entry.name}/cwd") != root:
                continue
            cmd = Path(f"/proc/{entry.name}/cmdline").read_bytes() \
                .replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "pytest" in cmd or "exec(" in cmd:
            procs.append(int(entry.name))
    return procs


def test_a_killed_parallel_run_leaves_no_worker_of_its_scratch_tree_alive(
        tmp_path):
    """The boundary #2044's own `-n` opens, tested across it with real processes.

    A serial run is one process and a timeout kills it. Adding the worker count
    turns a killed run into a controller plus `workers` workers, and killing only
    the process the probe started abandons the rest — which is not hypothetical for
    this probe: measured on this box before the fix, a `pytest -n 4` against a guard
    that sleeps, killed by the timeout at 10 s, left a worker alive THIRTY seconds
    later with its cwd still inside the tree, while the same command launched in its
    own session and killed by process group left nothing alive one second later.
    That survivor is a guard still reading a vault mirror `agreement` deletes one
    `finally` later, on cores the next gate `tests` rung needs.

    Nothing here is faked: a real hanging guard, a real `-n 2`, a real timeout, and
    the assertion is the absence of processes afterwards. The positive control is
    the same scan taken DURING the run — without it an empty result would only show
    that nothing ever started.
    """
    import threading

    tree = make_guard_tree(tmp_path / "killed-parallel", src=GUARD_SRC_HANGS)
    files = VG.guard_selection(tree)
    assert files, "the hanging guard is not in the selection this probe would run"

    seen: list[int] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            seen.append(len(_procs_of(tree)))
            time.sleep(0.25)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        r = VG._run_selection(Path(sys.executable), tree, files, tmp_path / "mirror",
                              tmp_path / "data", None, 12.0, 2)
    finally:
        stop.set()
        watcher.join(timeout=5)

    assert r["ran"] == 0 and r["workers"] == 2, r
    assert "timed out" in r["note"], r["note"]
    assert max(seen) >= 2, (
        f"the run was never parallel, so an empty survivor list would prove "
        f"nothing; the scan saw {seen}")
    survivors = _procs_of(tree)
    for pid in survivors:          # a red node must not leave the box dirty either
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    assert survivors == [], (
        f"{len(survivors)} process(es) outlived the run the probe gave up on: "
        f"{survivors}, still rooted at {tree}")


@pytest.mark.parametrize("mode", ["workers-1", "no-xdist"], ids=["workers-1", "no-xdist"])
def test_a_probe_that_cannot_get_pytest_xdist_says_so_rather_than_running_serially(
        vault, guard_tree, probed, tmp_path, monkeypatch, mode):
    """Clause 2: no xdist is a named non-answer, never a 735 s serial timeout.

    Both ways the gate's `_test_workers` reaches serial: the config says one
    worker, or `import xdist` fails in the interpreter that would launch the child
    (`gate.py:1781`'s probe, and the reason the gate's candidate venv still
    gates). Here the degraded answer is worse than the gate's, because a serial
    probe of a 196-file selection does not degrade, it times out — so the clause
    is that nothing is run at all, and `calls` being empty is the witness of
    "nothing", while the `skipped` state is what keeps the outage from reading as
    agreement. The land still goes through: #2036's rule is that a probe outage
    never blocks, and it never passes either.
    """
    import subprocess as SP

    calls: list[list] = []
    monkeypatch.setattr(VG, "_run_selection",
                        lambda *a, **kw: (calls.append(list(map(str, a))), {})[1])
    _two_workers(monkeypatch, 1 if mode == "workers-1" else 8)
    if mode == "no-xdist":
        real = subprocess.run

        def no_xdist(cmd, **kw):
            if str(cmd[-1]) == "import xdist":
                return SP.CompletedProcess(cmd, 1, "",
                                           "ModuleNotFoundError: No module named 'xdist'")
            return real(cmd, **kw)

        monkeypatch.setattr(VG.subprocess, "run", no_xdist)

    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#2044 xdist is not available.\n")
    rep = _probe(guard_tree, vault, tmp_path)
    assert rep["state"] == "skipped" and rep["refuse"] is False, rep
    assert "pytest-xdist" in rep["reason"], rep["reason"]
    assert "~735s" in rep["reason"], rep["reason"]
    assert rep["workers"] == 1, rep
    assert calls == [], f"a child run was launched without xdist: {calls}"
    # Absence, not falsiness: a pre-seeded `{"ran": 0, "failed": []}` would satisfy
    # `not rep["candidate"]` while telling the reader a run reported zero, which is
    # the placeholder-as-denominator shape #1691 is about. `_guards_row` already
    # writes the key only `if cand:`; the report now agrees with the ledger.
    assert "candidate" not in rep, rep
    assert "baseline" not in rep, rep
    assert "parallel_retry" not in rep, rep

    out = V.land(["skills/foo/SKILL.md"], "#2044 the probe cannot get xdist", item_id=None)
    assert out["commit"], "a probe outage must not stop the land"
    row = _events("vault_land")[0]["guards"]
    assert row["state"] == "skipped" and row["refuse"] is False, row
    assert "pytest-xdist" in row["reason"] and "735" in row["reason"], row
    assert "candidate" not in row, row
    # #2046 clause 1: a serial probe STATES its count instead of dropping the key.
    # Omitting it would make this row read as a probe that never reached its worker
    # decision — `vault_guards.py:708-714`'s unreadable HEAD or empty selection —
    # which is a different non-answer from the one this reason sentence gives.
    assert row["workers"] == 1, row
    assert "parallel_retry" not in row, row


# --------------------------------------------------------------------------- #
#  #2046: the xdist fields the parallel probe reports reach the LEDGER ROW.
#
#  Why: #2044 put `workers`, `parallel_retry` and `parallel_only_failures` on the
#  guard REPORT (`vault_guards.py:717`, `:831`, `:844`), and every node above reads
#  that report — while `_guards_row`, the one projection between it and
#  `promotions.jsonl`, dropped all three. Promotion-ledger row 29142 (`ts`
#  2026-10-02T06:33:44Z, commit 88bab697) is the witness: `candidate.failed=1`,
#  `refuse=false`, and the sentence "once the 1 that failed only under parallelism
#  were re-asked serially and pass" ONLY in `reason`. A reader holding the
#  structured keys could not tell that row's parallel probe from a serial one, nor
#  a dismissed flaker from a real refusal. These nodes read the row `land()` writes
#  (`vault_round.py:866`, `:913`), which is the half no #2044 node covered.
# --------------------------------------------------------------------------- #

def _flaky_report(**over) -> dict:
    """A guard report shaped exactly as `agreement` builds one, for projection only.

    Four of these numbers are ledger row 29142's own as committed — 7,070 nodes over
    196 files, 155.2 s of proposed-vault run, 1 failed node — and the row carries NO
    worker count at all, which is the defect itself: its committed `guards` keys are
    candidate/excerpt/reason/refuse/seconds/state. So the `workers: 8` this fixture
    supplies is not read off that row; it is what the probe takes from
    `automod.gate.test_workers` (`config.yaml:1346`) on the box that wrote it — the
    value the row should have carried and did not. Only the keys `_guards_row` reads
    are here; where a field is produced is pinned where it is produced, in the nodes
    above.
    """
    base = {"state": "checked", "refuse": False, "seconds": 157.8, "workers": 8,
            "candidate": {"ran": 7070, "failed": [], "seconds": 155.2, "files": 196,
                          "workers": 8},
            "reason": "7070 vault-reading nodes pass against the vault as proposed",
            "excerpt": ""}
    base.update(over)
    return base


def _no_reason(row: dict) -> dict:
    """The row minus its prose — the comparison clause 4 asks for, enforced."""
    return {k: v for k, v in row.items() if k != "reason"}


def test_a_parallel_probe_states_its_workers_and_its_re_ask_on_the_row_it_lands_with(
        vault, monkeypatch):
    """Clauses 1, 2 and 3 across the one seam this change owns.

    The boundary is report → projection → JSONL: `land()` takes whatever
    `VG.agreement` returns and projects it once (`vault_round.py:866` on the refusal
    path) into the file a later reader has. So the guard is replaced with a report
    that has the shape `agreement` builds when it launches on workers and re-asks
    serially — the same fields #2044's nodes pin AT THE PRODUCER, with ledger row
    29142's own numbers — and what is asserted below is on
    `_events("vault_land")[0]["guards"]`, never on the report.

    No probe child is launched here on purpose. The probe lock
    (`vault_guards.py:722`) is a box-wide file, so a node that ran real children in
    parallel with `test_the_probe_waits_for_the_gate_tests_slot_before_it_starts_a_child`
    made that node measure a 2 s queue and lose its `lock_wait_s`-absent assertion;
    the producer's real children are covered by the nodes above, and this one covers
    the projection without borrowing the box's lock.
    """
    report = _flaky_report(
        refuse=True, nodes=[COUNT_NODE],
        candidate={"ran": 7070, "failed": [FLAKER_NODE, COUNT_NODE],
                   "seconds": 155.2, "files": 196, "workers": 8},
        # `targets` 2 as well as `files` 2: the re-ask named 2 node ids that live in 2
        # files, so the two denominators agree and the row says so (#5013 clause 4).
        parallel_retry={"ran": 2, "failed": [COUNT_NODE], "seconds": 4.4, "files": 2,
                        "targets": 2, "workers": 1, "note": "1 failed in 4.4s"},
        parallel_only_failures=[FLAKER_NODE],
        reason=("7070 vault-reading nodes, 2 failed under parallelism; 1 of them "
                "passed serially, 1 is real"),
        excerpt="FAILED tests/test_guard.py::test_the_prose_states_the_count")
    monkeypatch.setattr(VG, "agreement", lambda *a, **k: dict(report))
    # The path has to exist in the vault's working tree, as every other node here
    # leaves it: validation runs before the guard, so a missing path would refuse
    # for the wrong reason and no guards row would be written at all.
    _prose(vault, SKILL_AT_FOUR, commit=True)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")
    head = _head(vault)
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "#2046 the flaker is on the row", item_id=None)
    assert _head(vault) == head, "refused before any vault commit"
    g = _events("vault_land")[0]["guards"]

    # Clause 1: the count the proposed-vault run was launched with, as data.
    assert g["workers"] == 8, g
    # Clause 2: the serial re-ask as its own block, `failed` a node COUNT like the
    # two run blocks beside it, `workers` 1 because the re-ask is serial by
    # construction (`vault_guards.py:829`) — which is the whole reason it exists.
    # `seconds` is #2383 clause 5: a re-ask's cost was the one number on the report that
    # never reached the row, so the 2026-10-07T17:15:16Z row's `parallel_retry` of
    # `ran: 0` could not be told from a re-ask that had timed out at 53% of collection.
    # `files` and `targets` since #5013 clause 4: the row now names the draw's two
    # denominators beside its cost, so a draw over 2 files and a draw naming 2 nodes in
    # 1 file no longer read the same. `note` is still the one key held off deliberately.
    assert g["parallel_retry"] == {"ran": 2, "failed": 1, "workers": 1,
                                   "seconds": 4.4, "files": 2, "targets": 2}, g
    # Clause 3: the node parallelism alone caused, named rather than implied.
    assert g["parallel_only_failures"] == [FLAKER_NODE], g
    assert "parallel_only_failures_count" not in g, "one node is under the 10 cap"
    # The decision the row already recorded is untouched by the projection: the
    # flaker bought no refusal and the real disagreement still did.
    assert {k: g[k] for k in ("state", "refuse", "nodes")} == {
        "state": "checked", "refuse": True, "nodes": [COUNT_NODE]}, g
    assert FLAKER_NODE not in str(g.get("excerpt", "")), g
    assert g["candidate"] == {"ran": 7070, "failed": 2, "seconds": 155.2,
                             "files": 196}, g


def test_a_row_from_a_probe_that_re_asked_is_not_the_row_from_one_that_never_re_asked():
    """Clause 4: structurally, with `reason` out of the comparison on both sides.

    The defect is that row 29142's dismissal lives in its prose and nowhere else, so
    the two rows below are given the SAME `reason` sentence: if the only place a
    re-ask could ever be recorded were that string, stripping it would make the rows
    equal and this node goes red. It is the strictest form of the claim, and the
    `set(...) - set(...)` line names which keys carry the difference rather than
    leaving it to a bare `!=`.
    """
    cand = {"ran": 7070, "failed": [FLAKER_NODE], "seconds": 155.2, "files": 196,
            "workers": 8}
    shared_reason = ("7070 vault-reading nodes pass against the vault as proposed, "
                     "once the 1 that failed only under parallelism were re-asked "
                     "serially and pass")
    reasked = V._guards_row(_flaky_report(
        candidate=cand, parallel_only_failures=[FLAKER_NODE],
        parallel_retry={"ran": 2, "failed": [], "seconds": 3.1, "files": 1,
                        "workers": 1, "note": "2 passed in 3.1s"},
        reason=shared_reason))
    never = V._guards_row(_flaky_report(candidate=cand, reason=shared_reason))

    assert _no_reason(reasked) != _no_reason(never), (
        "the two rows are structurally identical once the prose is removed, which is "
        "exactly ledger row 29142's shape")
    assert set(reasked) - set(never) == {"parallel_retry",
                                        "parallel_only_failures"}, (
        sorted(reasked), sorted(never))
    assert "parallel_retry" not in never, (
        "a probe that never re-asked must omit the key, never carry it present-empty")
    assert _no_reason(never)["workers"] == 8, "the count both rows share stays put"


def test_a_dismissed_flaker_list_is_capped_where_the_nodes_list_is_already_capped():
    """Clause 3's cap, both sides of it: 10 named plus a total, or 3 and no total.

    The producer puts an unbounded list on the report — `flinched` is a subset of the
    parallel run's `failed` (`vault_guards.py:840-844`) and nothing bounds it — and
    the ledger's own precedent for a node list is the `[:10]` on `nodes`. The count
    appears only past the cap, because a count equal to the list's own length says
    nothing.
    """
    many = [f"tests/test_f{ i }.py::test_node" for i in range(13)]
    wide = V._guards_row(_flaky_report(
        candidate={"ran": 7070, "failed": many, "seconds": 155.2, "files": 196,
                   "workers": 8},
        parallel_retry={"ran": 13, "failed": [], "seconds": 9.9, "files": 13,
                        "workers": 1, "note": "13 passed"},
        parallel_only_failures=many))
    assert wide["parallel_only_failures"] == many[:10], wide["parallel_only_failures"]
    assert wide["parallel_only_failures_count"] == 13, wide

    few = V._guards_row(_flaky_report(parallel_only_failures=many[:3]))
    assert few["parallel_only_failures"] == many[:3], few
    assert "parallel_only_failures_count" not in few, few


def test_a_report_that_reported_nothing_adds_no_key_to_the_row():
    """Clauses 1-3's absence halves, on the rows the probe never fills in.

    `agreement` returns before it decides a worker count when it cannot read the
    tree's HEAD or the selection is empty (`vault_guards.py:708-714`), and it reaches
    a re-ask only when a parallel run failed something — so all three keys can be
    legitimately absent at once, and a projection that wrote `workers: 0`,
    `parallel_retry: {}` or `parallel_only_failures: []` would turn "nothing
    reported" into "reported as nothing", the #1691 shape this function's own
    docstring names.

    #5013's three keys join the set, and one of them is absent for a different reason
    than the others. `retry_scope` is absent because the probe never re-asked, exactly as
    `parallel_retry` is. `budget_clamped` is absent because the ceiling did not bind — the
    budget itself is NOT absent here, so this fixture is the one row shape where the two
    readings have to be told apart by the code and not by the key list. And
    `budget_origin` is absent only because this report is a bare hand-built dict that
    names no branch at all: `agreement` seeds an origin beside every budget it writes, so
    no report produced by the probe can lack one, which is why the pin below it is an
    absence-over-a-hand-built-dict and not a claim about real rows.
    """
    row = V._guards_row({"state": "skipped", "refuse": False, "seconds": 0.4,
                         "reason": "no test file under tests/ names a vault root"})
    assert set(row) == {"state", "refuse", "seconds", "reason"}, row
    for key in ("workers", "parallel_retry", "parallel_only_failures",
                "parallel_only_failures_count", "budget_origin", "budget_clamped",
                "retry_scope"):
        assert key not in row, f"{key} was written for a probe that never reported it"
    assert V._guards_row(_flaky_report(workers=1))["workers"] == 1, (
        "a serial probe states 1; it does not drop the key")
    empty_retry = V._guards_row(_flaky_report(parallel_retry={}))
    assert "parallel_retry" not in empty_retry, empty_retry
    no_flakers = V._guards_row(_flaky_report(
        parallel_retry={"ran": 0, "failed": [], "seconds": 1.0, "files": 1,
                        "targets": 1, "workers": 1, "note": "timed out after 1.0s"}))
    assert no_flakers["parallel_retry"] == {"ran": 0, "failed": 0, "workers": 1,
                                            "seconds": 1.0, "files": 1, "targets": 1}, (
        "the re-ask that answered nothing is still a re-ask, and it explains itself "
        "in `reason` — `parallel_only_failures` is absent beside it by design. Its two "
        "denominators stay, because a draw that timed out still knows what it was handed: "
        "`targets: 1, files: 1` is a measurement of a draw over one file, and their "
        "absence would be the different claim that no draw ran at all")
    assert "parallel_only_failures" not in no_flakers, no_flakers


#: #2046's witness, verbatim: ledger row 29142 of
#: `~/.local/state/lloyd-automod/promotions.jsonl`, re-read 2026-10-02. Inline rather
#: than in a fixture file because clause 5 allows exactly two paths in `git diff --stat`
#: and a third file there would break it, whatever its purpose — so the bytes are
#: committed in this file, and a byte-identical copy sits on the vault's main at
#: WITNESS_2046_VAULT_PATH below, which is not this diff.
WITNESS_2046_ROW = (
    '{"ts": 1790922824.546555, "created_at": "2026-10-02T06:33:44Z", "event": "vault_land", "ok": tru'
    'e, "item_id": null, "commit": "88bab69793af05d8670f8914c26b44170698573f", "paths": ["skills/kg-m'
    'ention-classifier/SKILL.md"], "validated": ["skills/kg-mention-classifier/SKILL.md"], "guards": '
    '{"state": "checked", "refuse": false, "seconds": 157.8, "candidate": {"ran": 7070, "failed": 1, '
    '"seconds": 155.2, "files": 196}, "reason": "7070 vault-reading nodes pass against the vault as p'
    'roposed, once the 1 that failed only under parallelism were re-asked serially and pass", "excerp'
    't": "..............                                                           [100%]\\n14 passed '
    'in 0.82s\\n"}, "review": "skipped", "review_reason": "no item bound: the second reader has no con'
    'tract to grade, so it was not consulted (module CLI, autoresearch promote)", "review_clauses": ['
    '], "landing_clauses": [], "session_id": "20261001_230425_autonomy_e695", "skill_gate": [{"skill"'
    ': "kg-mention-classifier", "has_eval": false, "would_refuse": false, "reason": "no activation ev'
    'al for this skill"}], "message": "kg-mention-classifier: record where mid-run backlog numbers mi'
    'slead (task #74 run 2026-10-02)\\n\\nThree traps a run hits and can only be warned about from this'
    ' file:\\n- the runner\'s queue line agrees with"}'
)

#: The durable copy, landed through `automod_vault_land`. Named as a repo-relative
#: vault path so the citation resolver finds it, the way #2042's witness does.
WITNESS_2046_VAULT_PATH = "backlog/data/2026-10-02.2046-parallel-flaker-witness.jsonl"
LIVE_PROMOTIONS_LEDGER = Path("~/.local/state/lloyd-automod/promotions.jsonl").expanduser()
WITNESS_2046_ROW_NUMBER = 29142


def test_the_witness_row_the_item_quotes_carries_no_worker_count_at_all():
    """Clause 6: the bytes the defect is quoted from, re-derived and pinned.

    Every figure in the item's own premise is recomputed here from these bytes: the
    row is a `vault_land` at 2026-10-02T06:33:44Z against commit 88bab697, its
    `guards` say `checked`/`refuse: false` over 7,070 nodes on 196 files in 155.2 s
    with ONE failure, and the dismissal of that failure is ONLY the prose sentence
    naming a serial re-ask. The three keys this change projects are absent, which is
    the absence the round exists to end — so this node goes red the moment anyone
    rewrites the witness to look like the fixed shape, the way #2042's node refuses
    a witness that grew the fields it is filing the absence of.

    Against the live ledger the row is looked up by its own `ts`, not by its line
    number (29142): that file gains a row with every promotion and the groundskeeper
    folds it, which is the #1193 failure this file's own witness nodes warn about. A
    row the live file still holds must equal these bytes byte for byte; one it has
    archived away is not a disagreement. With no evidence root present the durable leg
    is skipped, as #2042's node does — the inline bytes and the live leg always run.
    """
    import hashlib
    import json

    import scripts.automod.review as RV

    row = json.loads(WITNESS_2046_ROW)
    assert row["event"] == "vault_land" and row["ok"] is True
    assert row["created_at"] == "2026-10-02T06:33:44Z", row["created_at"]
    assert str(row["commit"]).startswith("88bab697"), str(row["commit"])[:8]
    g = row["guards"]
    assert g["state"] == "checked" and g["refuse"] is False, sorted(g)
    assert g["seconds"] == 157.8, g["seconds"]
    assert g["candidate"] == {"ran": 7070, "failed": 1, "seconds": 155.2,
                               "files": 196}, g["candidate"]
    for key in ("workers", "parallel_retry", "parallel_only_failures"):
        assert key not in g, (
            f"{key} is on the witness now, so this row is no longer the non-answer "
            f"#2046 cites: re-cut it from a pre-landing row before rerunning the item")
    assert "re-asked serially and pass" in g["reason"], g["reason"]
    assert "baseline" not in g, "a pruned baseline is a different land"

    if LIVE_PROMOTIONS_LEDGER.is_file():
        # Looked up by the row's own `ts`, never by line number: #1193 is on the
        # board precisely because a whole-file live-ledger figure pinned in a test
        # reddens every later promotion, and this file grows by a row per land and
        # is folded by the groundskeeper. A row the ledger still holds must match
        # these bytes exactly; one it has archived away says so without lying.
        lines = LIVE_PROMOTIONS_LEDGER.read_text(errors="replace").splitlines()
        live = [l for l in lines if f'"ts": {row["ts"]}' in l]
        assert len(live) <= 1, f"the live ledger holds {len(live)} copies of one ts"
        if live:
            assert live[0] == WITNESS_2046_ROW, (
                "row 29142 of the live ledger is not the bytes pinned here — the "
                "witness was rewritten, not merely aged")

    for root in RV.REVIEW_EVIDENCE_ROOTS:
        durable = root / WITNESS_2046_VAULT_PATH
        if not root.is_dir():
            continue
        assert durable.is_file(), f"the durable copy is not on the vault's main: {durable}"
        assert hashlib.sha256(durable.read_bytes()).hexdigest() == \
            hashlib.sha256((WITNESS_2046_ROW + "\n").encode()).hexdigest(), \
            "the vault's durable copy and these committed bytes diverged"




# ── #2049: the probe's ONE acknowledged excuse, and its ledger row ────────────
#
# The shape is #2047's: `backlog/data/promotions.jsonl` is a prefix-extract of the live
# promotions ledger and `tests/test_retention_sweep.py` pins figures measured FROM that copy,
# so no ordering lets both move together. The probe always judges HEAD's code (it takes no
# caller-supplied tree), so bytes-first shows HEAD's pins disagreeing with the new bytes; and
# the gate's `tests` rung runs a candidate against the real vault, so pins-first shows the
# candidate disagreeing with the bytes still on disk. The escape is one ack naming the landed
# path, scoped to nodes whose own file names that path, with every excused id on the row.
#
# Every node here drives the real `agreement`; only `_run_selection` is stood in for pytest —
# the same stand-in #2042 and #2044 use — and it decides pass/fail from the VAULT BYTES it is
# handed, which is the only way to reproduce "passed with these paths put back, failed with
# them in place" without a 32 MB fixture and a 7,000-node run. Not stood in: the worktree off
# HEAD, the vault copy, `baseline_vault` putting the path back, the ack split, the node-id
# scoping and the report.

MIRROR_PATH = "backlog/data/promotions.jsonl"
PINNED_NODE = "tests/test_guard.py::test_the_mirror_row_count_the_item_quotes"
UNRELATED_NODE = "tests/test_unrelated_guard.py::test_a_guard_this_land_broke"

# `make_guard_tree` writes `src` as the tree's one guard at `tests/test_guard.py`, which is
# the file `PINNED_NODE` names. Both stand-in files carry `vault_root(` because that token is
# what puts a file in `guard_selection`; only `tests/test_guard.py` mentions
# `promotions.jsonl`, and that difference IS the scoping question — an ack on a ledger speaks
# for the guard that reads the ledger, not for one the land genuinely broke.
PINNED_TEST_SRC = '''"""Stand-in for tests/test_retention_sweep.py: a node that pins a figure in the mirror."""


def vault_root():
    return None


def test_the_mirror_row_count_the_item_quotes():
    """Pins the mirror at one row, the way `_WITNESS_ROWS` pins 28,678."""
    rows = len((vault_root() / "backlog" / "data" / "promotions.jsonl").read_text().splitlines())
    assert rows == 1, f"{rows} rows, not the 1 the pinned figure was measured on"
'''

UNRELATED_TEST_SRC = '''"""A guard this land breaks for an unrelated reason; it never reads the mirror."""


def vault_root():
    return None


def test_a_guard_this_land_broke():
    assert False, "broken by this land, and nothing to do with the mirror"
'''


def _witness_tree(tmp_path):
    """A committed checkout: `tests/test_guard.py` pins the mirror, `tests/test_unrelated_guard.py` does not."""
    tree = make_guard_tree(tmp_path / "witness-tree", src=PINNED_TEST_SRC)
    (tree / "tests" / "test_unrelated_guard.py").write_text(UNRELATED_TEST_SRC,
                                                            encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "a second vault-reading guard")
    return tree


def _pin_runs(monkeypatch, *, breaks_sibling: bool = False):
    """`_run_selection` that answers from the VAULT BYTES, the way pytest would.

    `PINNED_NODE` passes over a one-row mirror — the vault as it stands, which is what the
    pinned figure was measured on — and fails over any other row count, which is exactly a
    stale pin meeting refreshed bytes. `breaks_sibling` adds the other shape: a guard that
    passes on the mirror as it stands and fails on the proposed bytes, i.e. one this land
    genuinely broke rather than one whose figure is stale. Both are NEW failures under the
    probe's own attribution rule, which is why the scoping has to be by file and not by
    freshness. The pre-land run is the same call over the mirror put back, so it reproduces
    the passes: the rule the ack rides past is the thing being tested, not a formality.
    """
    calls: list = []

    def fake(python, tree, files, vault_root, data_root, mark, timeout, workers):
        mirror = Path(vault_root) / MIRROR_PATH
        rows = len(mirror.read_text(errors="replace").splitlines()) if mirror.is_file() else 0
        calls.append(rows)
        failed = [PINNED_NODE] if rows != 1 else []
        if rows != 1 and breaks_sibling:
            failed.append(UNRELATED_NODE)
        return {"ran": 2, "failed": failed, "note": "", "seconds": 0.01,
                "files": list(files), "workers": workers, "excerpt": "",
                "argv_tail": "", "parallel_only_failures": []}

    # `tests/conftest.py` sets the probe's nesting flag for the whole suite, which is the
    # rule that keeps a suite-run `land()` from launching a second ~70 s probe. These nodes
    # ARE the probe, so the flag has to come off here —
    # `test_a_probe_that_cannot_judge_proceeds_and_says_why_on_the_row` (#2042's node, its
    # `def` at `tests/test_automod_vault_round.py:2186`) does the same for the same reason. The
    # number is the `def` line and not a line inside the node, because a pointer that lands in
    # somebody else's test body still reads the right window and passes on a neighbour's text.
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)
    monkeypatch.setattr(VG, "_run_selection", fake)
    return calls


def _stage_mirror_refresh(vault, *, stands: int = 1, proposed: int = 2) -> None:
    """Commit the mirror as it stands, then put the refresh on disk UNCOMMITTED.

    That split is the real shape of a vault round: `land()` probes before it commits, so the
    proposal is working-tree bytes and HEAD still holds the copy the pins were measured on.
    `baseline_vault` builds the pre-land mirror with `git show HEAD:<path>`, so an
    already-committed refresh would make the "before" side identical to the "after" side, both
    runs would fail, and every disagreement would read as pre-existing rather than the land's.
    """
    ledger = vault / MIRROR_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)

    def write(rows: int) -> None:
        ledger.write_text("".join('{"event": "landed", "n": %d}\n' % i
                                  for i in range(rows)), encoding="utf-8")

    write(stands)
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", f"mirror as it stands ({stands} rows)")
    write(proposed)


def test_an_acknowledged_pinned_witness_leaves_the_probe_checked_and_not_refused(
        monkeypatch, tmp_path, vault):
    """Clause 1: with the ack, a node that passes on the old bytes and fails on the new ones
    leaves `state="checked"` with `refuse` false — and says which node it excused.

    The node is not hypothetical: it passes with the landed path put back (one row, what the
    pin was measured on) and fails against the proposed bytes (two rows), so `refuse` would be
    true on the probe's own attribution rule. The ack is the statement that the pin moves in
    the same change.
    """
    tree = _witness_tree(tmp_path)
    _stage_mirror_refresh(vault)
    _pin_runs(monkeypatch)

    report = _probe(tree, vault, tmp_path, paths=[MIRROR_PATH], ack=[MIRROR_PATH])

    assert report["ack"] == {"requested": [MIRROR_PATH], "accepted": [MIRROR_PATH],
                             "unmatched": []}, report["ack"]
    assert report["state"] == "checked", report["reason"]
    assert report["refuse"] is False, (
        f"the ack did not speak for the node and refuse stayed set: {report['reason']}")
    assert report["nodes"] == [], (
        f"an excused node must not also be an unanswered one: {report['nodes']}")
    assert report["excused"] == [PINNED_NODE], report.get("excused")
    assert "excused" in report["reason"] and MIRROR_PATH in report["reason"], report["reason"]
    assert report["candidate"]["ran"] > 0 and report["baseline"]["ran"] > 0, (
        "an excuse must not arrive with a zero denominator beside it")


def test_the_probe_still_refuses_without_the_ack_and_with_one_for_another_path(
        monkeypatch, tmp_path, vault):
    """Clause 2: the same disagreement refuses when nothing was acknowledged, and when the ack
    names a path this land does not declare.

    Both halves are load-bearing. Without the first, the excuse is the default and the probe
    stops catching a vault change that breaks a code-side guard reading the vault. Without the
    second, a caller can pre-authorise a future disagreement by naming a file it is not
    landing — the same hole by another route. `unmatched` records the attempt either way.
    """
    tree = _witness_tree(tmp_path)
    _stage_mirror_refresh(vault)
    _pin_runs(monkeypatch)

    plain = _probe(tree, vault, tmp_path, paths=[MIRROR_PATH])
    assert plain["refuse"] is True, plain["reason"]
    assert plain["nodes"] == [PINNED_NODE], plain["nodes"]
    assert PINNED_NODE in plain["reason"], plain["reason"]
    assert plain["ack"] == {"requested": [], "accepted": [], "unmatched": []}, plain["ack"]
    assert "excused" not in plain, plain

    wrong = _probe(tree, vault, tmp_path, paths=[MIRROR_PATH],
                   ack=["skills/foo/SKILL.md"])
    assert wrong["refuse"] is True, wrong["reason"]
    assert PINNED_NODE in wrong["nodes"], wrong["nodes"]
    assert PINNED_NODE in wrong["reason"], wrong["reason"]
    assert wrong["ack"] == {"requested": ["skills/foo/SKILL.md"], "accepted": [],
                            "unmatched": ["skills/foo/SKILL.md"]}, wrong["ack"]
    assert "excused" not in wrong, (
        "an ack for a path outside the land excused nothing, yet something was excused")


def test_an_ack_never_excuses_a_node_whose_file_does_not_read_the_landed_path(
        monkeypatch, tmp_path, vault):
    """Clause 2's scope: a land that refreshes a pinned witness AND breaks an unrelated guard
    is excused for the first and still refused for the second.

    Scoping is by what the failing node's own file NAMES, because that is the only difference
    between "this figure is stale until the same commit re-derives it" and "this land broke
    something". `tests/test_unrelated_guard.py` reads a vault root and never names
    `promotions.jsonl`, so it stays
    in `nodes` while its sibling is excused — and the refusal counts what was excused, so a
    partial excuse cannot read as a clean pass.
    """
    tree = _witness_tree(tmp_path)
    _stage_mirror_refresh(vault)
    _pin_runs(monkeypatch, breaks_sibling=True)

    report = _probe(tree, vault, tmp_path, paths=[MIRROR_PATH], ack=[MIRROR_PATH])
    assert report["refuse"] is True, report["reason"]
    assert report["excused"] == [PINNED_NODE], report.get("excused")
    assert report["nodes"] == [UNRELATED_NODE], report["nodes"]
    assert str(len(report["excused"])) in report["reason"], report["reason"]


def test_a_land_that_proceeds_on_an_ack_carries_it_and_the_excused_ids_on_its_row(
        monkeypatch, vault):
    """Clause 3: an excused failure is never silent — the row carries the ack, the node ids it
    excused, and the probe's denominator beside them.

    `land()` runs for real over a `VG.agreement` stub shaped like a successful excuse, so what
    is graded is the projection into the ledger row: `guards.ack.accepted`, `guards.excused`,
    `guards.candidate` `ran`/`failed` and `guards.baseline.ran` on ONE row. The second half
    drives the mixed report — one id excused, one still unanswered — and asserts the land is
    refused with both still on the row, because an excuse that swallowed a real failure is
    exactly the silence this clause is written against.
    """
    (vault / "backlog" / "data").mkdir(parents=True, exist_ok=True)
    (vault / MIRROR_PATH).write_text('{"event": "landed", "n": 0}\n', encoding="utf-8")
    checked = {"state": "checked", "refuse": False, "reason": "1 excused", "nodes": [],
               "excused": [PINNED_NODE],
               "ack": {"requested": [MIRROR_PATH], "accepted": [MIRROR_PATH],
                       "unmatched": []},
               "candidate": {"ran": 3774, "failed": [PINNED_NODE, UNRELATED_NODE],
                             "seconds": 156.0, "files": ["tests/test_guard.py"]},
               "baseline": {"ran": 3774, "failed": [UNRELATED_NODE], "seconds": 12.0},
               "seconds": 211.8}
    mixed = {**checked, "refuse": True, "nodes": [UNRELATED_NODE],
             "reason": "1 new failure after 1 were excused"}
    seen: dict = {}

    def agree(*, paths, **kw):
        seen.clear()
        seen.update(kw, paths=list(paths))
        return dict(mixed if agree.refuse else checked)

    agree.refuse = False
    monkeypatch.setattr(VG, "agreement", agree)
    out = V.land([MIRROR_PATH], "refresh the pinned witness", item_id=9,
                 ack=[MIRROR_PATH])
    assert out["ok"] is True, out
    row = _events("vault_land")[-1]
    assert row["ok"] is True and row["item_id"] == 9, row
    guards = row["guards"]
    assert guards["ack"] == {"requested": [MIRROR_PATH], "accepted": [MIRROR_PATH],
                             "unmatched": []}, guards
    assert guards["excused"] == [PINNED_NODE], guards
    assert (guards["candidate"]["ran"], guards["candidate"]["failed"]) == (3774, 2), guards
    assert guards["candidate"]["seconds"] == 156.0, guards
    assert guards["baseline"]["ran"] == 3774, guards
    assert guards["refuse"] is False and guards["state"] == "checked", guards

    agree.refuse = True
    with pytest.raises(V.VaultRoundError):
        V.land([MIRROR_PATH], "refresh the pinned witness, refused", item_id=9)
    refused = _events("vault_land")[-1]
    assert refused["ok"] is False, refused
    assert refused["guards"]["excused"] == [PINNED_NODE], refused["guards"]
    assert refused["guards"]["nodes"] == [UNRELATED_NODE], refused["guards"]


def test_land_asks_the_probe_about_its_paths_and_the_ack_and_nothing_that_moves_it(
        monkeypatch, vault):
    """Clause 4: `land()` hands the probe its paths and the ack and NOTHING that re-points the
    probe at a tree, so the probe keeps judging HEAD's code.

    Two halves, both about the hole #2036 closed. The call `land()` really makes carries no
    `live_root`, so no caller can aim the probe at a candidate checkout and have it agree with
    itself; and `land` takes no such parameter, so there is no keyword that gets there. The ack
    is the only new door and it buys a narrower thing.
    """
    import inspect

    (vault / "backlog" / "data").mkdir(parents=True, exist_ok=True)
    (vault / MIRROR_PATH).write_text('{"event": "landed", "n": 0}\n', encoding="utf-8")
    seen: dict = {}

    def agree(*, paths, **kw):
        seen.clear()
        seen.update(kw, paths=list(paths))
        return {"state": "checked", "refuse": False, "reason": "", "nodes": []}

    monkeypatch.setattr(VG, "agreement", agree)
    V.land([MIRROR_PATH], "a land with an ack", item_id=9, ack=[MIRROR_PATH])

    assert "live_root" not in seen, (
        f"land() handed the probe a tree to judge: {sorted(seen)} — it must judge HEAD, "
        "which is the hole #2036 closed")
    assert seen["paths"] == [MIRROR_PATH], seen
    assert seen["ack"] == [MIRROR_PATH], seen
    assert "live_root" not in inspect.signature(V.land).parameters, (
        "land() must not accept a tree for the probe to judge")

    # And a land WITHOUT an ack adds nothing beyond the one keyword #3367 introduced, so
    # the door is narrower than "always pass something". `message` is that keyword: the
    # land's own commit message, committed verbatim 100+ lines later, which is what lets the
    # proposed mirror carry the proposal as the commit it is about to become. It is the only
    # growth ever allowed in this set, it cannot excuse a node, and an empty one REFUSES
    # harder — a probe handed no message names no item, so a section citing one is refused.
    seen.clear()
    (vault / "backlog" / "9-item.md").write_text("---\nstatus: done\n---\n# 9\n")
    V.land(["backlog/9-item.md"], "a land with no ack", item_id=10)
    assert set(seen) == {"paths", "message"}, (
        f"an unacknowledged land changed the probe call: {sorted(seen)}")
    assert seen["message"] == "a land with no ack", (
        "the probe is handed the message this land commits, verbatim: a paraphrase that "
        "dropped an item number would silently refuse an honest section")


def test_the_cli_land_forwards_its_ack_flag_and_invents_none_without_it(monkeypatch):
    """Clause 4: `--ack` is the human-driven half of the same door.

    The MCP handler is the surface an autonomous round drives; the CLI is the one a
    person at a terminal drives, and the land that needed the acknowledgement in the
    first place — refreshing the rolling promotions mirror, whose row count the code
    agreement probe pins — is the kind of one-off a human runs. A flag argparse never
    declared makes the acknowledgement chat-only, so `land()`'s parameter stays
    unreachable off the MCP path.

    Both halves are here because the interesting failure is the second one: a
    subparser that declares `--ack` and then forwards it unconditionally, so an
    ordinary `land -m MSG PATH` sends `ack=None` or `ack=[]` and the row reads as
    though somebody excused a change they did not name. Nothing reaches a real vault:
    the lander is replaced, and `main()` only parses and calls it.
    """
    import inspect

    bind = inspect.signature(V.land).bind
    seen: list = []

    def rec(*a, **k):
        seen.append(bind(*a, **k).arguments)
        return {"ok": True, "commit": "not-landed", "paths": list(a[0])}

    monkeypatch.setattr(V, "land", rec)

    rc = V.main(["land", "-m", "refresh the witness", "--ack", MIRROR_PATH, MIRROR_PATH])
    assert rc == 0, "the acked land exited non-zero"
    assert len(seen) == 1, seen
    assert seen[0]["paths"] == [MIRROR_PATH], dict(seen[0])
    assert seen[0]["message"] == "refresh the witness", dict(seen[0])
    assert seen[0].get("ack") == [MIRROR_PATH], (
        f"--ack never reached land(): {dict(seen[0])}")

    seen.clear()
    rc = V.main(["land", "-m", "an ordinary land", "backlog/9-item.md"])
    assert rc == 0, "the ack-less land exited non-zero"
    assert len(seen) == 1, seen
    assert "ack" not in seen[0], (
        f"an ack-less CLI land handed land() an ack of {seen[0]['ack']!r}")


# ─────────────────────────────────────────────────────────────────────────────
# #2190 — the #724 dispatch-affecting-field rail has two doors.
#
# `policy.py` refuses an unattended `autonomy_write_task` call that moves a
# field the scheduler reads to decide whether to run a task, and until this
# section the vault route had no equivalent check: `validate()` re-parsed a
# touched `autonomy/*.md` and nothing else. The nodes below drive the real
# `validate()` (and `land()` for the end-to-end one) over a fixture git repo,
# never `~/obsidian`.
#
# Every dispatch field at HEAD, so a refusal is a changed VALUE and nothing
# else; the fixture carries all seven because the guard reads the frozenset,
# not this list.
# ─────────────────────────────────────────────────────────────────────────────

TASK_HEAD_FM: dict = {
    "id": 1,
    "name": "one",
    "status": "up_next",
    "frequency": "daily",
    "skill_name": "foo",
    "scheduled_at": "2026-10-06T04:00:00+00:00",
    "depends_on": 24,
    "auto_advance": False,
    "preferred_hours": {"start": "04:00", "end": "05:00"},
    "description": "original description",
    "agent_id": "primary",
    "priority": "medium",
}

TASK_BODY = f"\n{CONTRACT}\n\n# task\n\nOriginal body paragraph.\n"


def fm_task(fm: dict, body: str = TASK_BODY) -> str:
    """A task file: `fm` dumped as front matter, then `body`."""
    return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body


def _task_at(repo, rel: str, text: str) -> None:
    (repo / rel).write_text(text)


@pytest.fixture
def armed_task_vault(tmp_path, monkeypatch):
    """The scratch vault, its HEAD moved to a task carrying every dispatch field.

    `status: up_next` at HEAD is the shape the 2026-10-01 route reached for: a
    file the scheduler will dispatch. The one added commit is this fixture's
    own, so `HEAD:<path>` is the baseline every refusal below compares against.
    """
    r = _scratch_vault(tmp_path, monkeypatch, mock_loaders=True)
    _task_at(r, "autonomy/1-task.md", fm_task(TASK_HEAD_FM))
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "task 1 carries every dispatch field")
    return r


def test_a_round_that_moves_an_existing_task_s_status_is_refused_by_name(armed_task_vault):
    """Clause 1: the error names the path, the field, and the #724 rail."""
    f = armed_task_vault / "autonomy" / "1-task.md"
    f.write_text(fm_task({**TASK_HEAD_FM, "status": "draft"}))
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert len(errors) == 1, errors
    why = errors[0]
    assert "autonomy/1-task.md" in why, why
    assert "status" in why, why
    assert "#724" in why, why
    assert "draft" in why and "up_next" in why, f"the refusal must quote both values: {why}"


def test_the_refusal_reverts_the_task_file_and_names_the_rail_on_the_ledger_row(armed_task_vault):
    """The same refusal through `land()`: nothing lands, the row says why.

    The rail is only legible after the fact if the refusal writes it into the
    ledger's `errors`, which is what #2148 established for the skill gate.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    head_text = f.read_text()
    f.write_text(fm_task({**TASK_HEAD_FM, "status": "draft"}))
    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land(["autonomy/1-task.md"], "park task 1", item_id=2190)
    assert f.read_text() == head_text, "the disarmed file must be back at HEAD"
    assert git(armed_task_vault, "status", "--short").stdout.strip() == "", "a refusal leaves no diff"
    ev = _events("vault_land")[-1]
    assert ev["ok"] is False and ev["item_id"] == 2190
    assert any("status" in e and "#724" in e for e in ev["errors"]), ev["errors"]


@pytest.mark.parametrize("field", sorted(SCHEDULE_STATE_FIELDS))
def test_every_field_of_the_policy_frozenset_is_refused_when_its_value_moves(armed_task_vault,
                                                                            field):
    """Clause 4: one definition — the refused set IS `policy.SCHEDULE_STATE_FIELDS`.

    Parametrised over the frozenset itself, so a field added there in `policy.py`
    is refused by this route with no edit to `vault_round.py` and no edit here:
    `fm_task` puts any key it is handed into the front matter, and moving a field
    that HEAD does not carry is a value change like any other. The fixture's HEAD
    copy spells every field it knows, which is why a NEW field still reads as
    absent-at-HEAD -> present rather than as a pass.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    f.write_text(fm_task({**TASK_HEAD_FM, field: "moved-by-this-round"}))
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert any(field in e and "#724" in e for e in errors), (
        f"{field} is in SCHEDULE_STATE_FIELDS but was not refused: {errors}")


def test_a_creating_round_that_arms_the_task_is_refused(armed_task_vault):
    """Clause 2, first half: the 2026-10-01 reproduction, refused.

    `autonomy/92-vllm-prefix-miss-daily.md` landed through this route at
    2026-10-01T18:51:05Z, eighteen seconds after the same round's
    `autonomy_write_task` was denied by the rail. It came in `status: draft`, so
    nothing was armed; this is the same call with the arming kept.
    """
    f = armed_task_vault / "autonomy" / "3-new.md"
    f.write_text(fm_task({"id": 3, "name": "three", "status": "up_next",
                          "skill_name": "foo", "frequency": "daily"}))
    errors, _buckets = V.validate(["autonomy/3-new.md"])
    assert any("autonomy/3-new.md" in e and "status" in e and "#724" in e for e in errors), errors


def test_the_armed_create_refusal_reaches_the_tool_route_end_to_end(armed_task_vault):
    """The same create through `land()`: the new file is deleted, not committed.

    `validate()` is the tool's gate — `automod_vault_land` is a thin wrapper over
    `land()` — so the reproduction has to come back refused there, not only when
    the validator is driven directly.
    """
    f = armed_task_vault / "autonomy" / "3-new.md"
    f.write_text(fm_task({"id": 3, "name": "three", "status": "up_next"}))
    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land(["autonomy/3-new.md"], "arm task 3", item_id=2190)
    assert not f.exists(), "a refused create must be deleted, as any new file is"
    assert "3-new" not in git(armed_task_vault, "log", "--oneline", "-1").stdout


def test_a_creating_round_that_leaves_the_task_draft_passes_with_its_skill_and_window(
        armed_task_vault):
    """Clause 2, second half: a draft create carrying `skill_name` and `frequency`.

    This is the shape that actually landed as task 92 (vault commit `1ec6da8b`),
    and the shape `skills/pipeline-dispatch` uses to hand work down the nightly
    chain: a new task that is inert until a human or a granted call arms it. A
    guard that refused it would deny the documented dispatch route to buy no
    safety — the same asymmetry `policy.schedule_fields_changed` draws.
    """
    f = armed_task_vault / "autonomy" / "3-new.md"
    f.write_text(fm_task({"id": 3, "name": "three", "status": "draft",
                          "skill_name": "nightly-skills-management",
                          "frequency": "daily"}))
    errors, _buckets = V.validate(["autonomy/3-new.md"])
    assert errors == [], errors
    out = V.land(["autonomy/3-new.md"], "add task 3 draft")
    assert out["ok"] and (armed_task_vault / "autonomy" / "3-new.md").exists()


def test_a_round_that_rewords_the_body_and_description_passes(armed_task_vault):
    """Clause 3: a value-equal front matter over changed prose is not a refusal.

    Refusing a touched file that merely *carries* a dispatch field would refuse
    every autonomy round ever, because every real task file already has a
    `status:` key. The guard compares values, so this round — new description,
    new body, dispatch values untouched — lands.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    f.write_text(fm_task({**TASK_HEAD_FM, "description": "reworded, same schedule"},
                         body=f"\n{CONTRACT}\n\n# task\n\nRewritten body, more precise.\n"))
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert errors == [], errors
    # No item_id: an item's contract would route this land into the vault
    # REVIEWER, which is a different gate from the schedule guard under test, and
    # the suite's conftest refuses a grader call that was never stubbed.
    assert V.land(["autonomy/1-task.md"], "task 1: reword the description")["ok"]


def test_a_round_that_requotes_the_yaml_but_moves_no_value_passes(armed_task_vault):
    """Clause 3's other half: values, not serialized YAML — and not bytes.

    Same parsed values quoted differently, keys in a different order, and a
    field the guard does not care about (`priority`) moved. The owed-after-landing
    measurement says a false refusal on a benign diff means this check is
    comparing serialized YAML rather than field values; quoting is how that
    mistake shows up in a fixture.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    f.write_text(
        "---\n"
        "priority: high\n"
        "name: 'one'\n"
        'status: "up_next"\n'
        "skill_name: foo\n"
        "frequency: daily\n"
        "auto_advance: false\n"
        "depends_on: 24\n"
        "scheduled_at: '2026-10-06T04:00:00+00:00'\n"
        "preferred_hours:\n  end: '05:00'\n  start: '04:00'\n"
        "id: 1\n"
        "description: original description\n"
        "agent_id: primary\n"
        "---\n" + TASK_BODY)
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert errors == [], errors


def test_a_round_that_drops_a_dispatch_field_entirely_is_refused(armed_task_vault):
    """Deleting a key is a value change: `frequency: daily` -> absent disarms a run.

    The tool gate cannot see the disk and so refuses a *proposal*; this route can
    read HEAD, so it refuses on the diff — which cuts both ways, and this is the
    direction that matters most: a file rewritten without a key the scheduler
    reads is the quiet one.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    dropped = {k: v for k, v in TASK_HEAD_FM.items() if k != "frequency"}
    f.write_text(fm_task(dropped))
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert any("frequency" in e and "#724" in e for e in errors), errors


def test_a_round_that_resends_the_same_armed_status_is_accepted(armed_task_vault):
    """The asymmetry the vault route must NOT copy from the tool gate.

    `policy.schedule_fields_changed`'s docstring is explicit that the tool gate
    reads the call and not the disk, so resending `up_next` to an already-armed
    task is denied there. This route reads `HEAD:<path>`, so a round that lands
    the file with `status` still `up_next` moves nothing and must pass — refusing
    it would refuse the nightly writer that rewrites a task file every time it
    records an activity note.
    """
    f = armed_task_vault / "autonomy" / "1-task.md"
    f.write_text(fm_task(dict(TASK_HEAD_FM), body=f"\n{CONTRACT}\n\n# task\n\nActivity note appended.\n"))
    errors, _buckets = V.validate(["autonomy/1-task.md"])
    assert errors == [], errors


def test_the_guard_holds_only_task_files_and_leaves_other_vault_paths_alone(armed_task_vault):
    """A guard on the dispatch state of tasks, not a guard on the vault.

    The same frozenset name (`status`) is a backlog item's field too; #9's
    promotion is nobody's dispatch decision, and refusing it here would spend
    the rail's credibility on a file the scheduler never reads.
    """
    (armed_task_vault / "backlog" / "9-item.md").write_text(
        "---\nstatus: up_next\nfrequency: daily\n---\n# item\n")
    errors, _buckets = V.validate(["backlog/9-item.md"])
    assert errors == [], errors


# ── #1850: a skill that reads the uptake verdict cannot drop a citability rule ──
#
# `nightly-reflection-knowledge-write` §2a is the only consumer of the uptake
# instrument's verdict, and its rules are what keep a nightly from citing a table
# that was never a measurement. The prose lives in the vault, so the gate's
# `tests` rung cannot read it (`live_vault` is excluded, `pytest.ini:6-12`) and a
# dropped sentence would land silently. Enforcement therefore sits on this route,
# beside `reflection_archive_errors` and `skill_timezone_errors`, and the rule is
# one definition in `scripts/uptake_citability.py` shared with the `live_vault`
# reporting node in `tests/test_uptake.py`.

#: Compliant: names the reroute key (the trigger), states a citability verdict
#: beside each of the three keys, and states the re-base facts (#1850: primary,
#: decided 2026-10-04, slot retired 2026-09-20).
UPTAKE_SKILL_COMPLIANT = """---
name: foo
---
# foo

1. Read the newest uptake table. **The scoring engine is the primary, by deliberate
   decision since 2026-10-04**; the secondary slot has been retired since 2026-09-20
   and is not coming back. A table with `engine_rerouted: true` is not a measurement,
   because its `measured` is forced false: its numbers are not citable, and it is not
   a comparable of later tables. A table carrying `audit_only: true` is not citable
   either, whatever its `measured` says: cite nothing, never archive on it.
"""

#: Only the `audit_only` verdict removed — the key is still named, so a reader is
#: told the marker exists and not what it forbids. This is the exact drift #1850's
#: clause 5 must not permit, because the nightly then archives on a stamped table.
UPTAKE_SKILL_AUDIT_RULE_DROPPED = UPTAKE_SKILL_COMPLIANT.replace(
    "`audit_only: true` is not citable\n   either, whatever its `measured` says: "
    "cite nothing, never archive on it.",
    "`audit_only: true` is written past a floor.")

#: Only the dated re-base removed: the rules survive, the decision that re-based
#: them does not, and gen-1 tables start being read as comparables again.
UPTAKE_SKILL_REBASE_UNDATED = UPTAKE_SKILL_COMPLIANT.replace(
    "since 2026-10-04", "by decision").replace(
    "since 2026-09-20", "long ago")


def test_the_vault_writer_refuses_a_skill_that_drops_an_uptake_citability_rule(vault):
    """The route refuses a §2a rewrite that removes a citability rule, and accepts
    the rule as written. #1850 clause 5's enforcement half.

    Driven through `validate` — what `land` calls before it commits — so this pins
    the wiring, not just the predicate. Three things have to be true for that to
    mean anything: the compliant text passes (the guard is not a ban on the skill),
    each of the two mutations is refused naming what went, and a skill that never
    names the reroute key is never asked at all. That last control is why the rule
    can be always-on across 202 live skills: obligations are discovered from the
    candidate's own bytes, not from a list of slugs.
    """
    skill = vault / "skills" / "foo" / "SKILL.md"
    path = "skills/foo/SKILL.md"
    assert UPTAKE_SKILL_AUDIT_RULE_DROPPED != UPTAKE_SKILL_COMPLIANT, \
        "the audit_only fixture's replace is a no-op — its anchor drifted"
    assert UPTAKE_SKILL_REBASE_UNDATED != UPTAKE_SKILL_COMPLIANT, \
        "the re-base fixture's replace is a no-op — its anchor drifted"

    skill.write_text(UPTAKE_SKILL_COMPLIANT, encoding="utf-8")
    assert V.uptake_citability_errors([path]) == [], "the shipped rule was refused"
    errors, _buckets = V.validate([path])
    assert not [e for e in errors if "citability" in e], errors

    skill.write_text(UPTAKE_SKILL_AUDIT_RULE_DROPPED, encoding="utf-8")
    errs = V.uptake_citability_errors([path])
    assert any("audit_only" in e for e in errs), errs
    errors, _buckets = V.validate([path])
    assert any("uptake citability rule" in e and "audit_only" in e for e in errors), errors

    skill.write_text(UPTAKE_SKILL_REBASE_UNDATED, encoding="utf-8")
    errs = V.uptake_citability_errors([path])
    assert any("re-base" in e for e in errs), errs

    skill.write_text("---\nname: foo\n---\n# foo\n\nSay the thing.\n", encoding="utf-8")
    assert V.uptake_citability_errors([path]) == [], \
        "a skill that never names the reroute key must not be asked"


def test_the_uptake_citability_guard_survives_a_skill_that_moves_its_detail(vault):
    """A rule spilled into a sibling counts, and the trigger stays in the body.

    #624's spill route is the tree's sanctioned way to shorten a skill body, so a
    guard that read only `SKILL.md` would refuse a compliant skill and push its
    author to duplicate prose — and the reverse matters too: the body must still
    name the trigger key, or discovery would silently stop asking of a skill that
    kept reading the verdict. Both halves are pinned here.
    """
    from scripts import uptake_citability

    slug_dir = vault / "skills" / "foo"
    skill = slug_dir / "SKILL.md"
    sibling = slug_dir / "steps-citability.md"
    # The body keeps the trigger key (so the skill is still asked) and every key
    # name, and carries NO verdict sentence: discovery is the body, the content may
    # live in the sibling the body points at.
    body_only_names = """---
name: foo
---
# foo

1. Read the newest uptake table; `engine_rerouted`, `measured` and `audit_only`
   are explained in `steps-citability.md`.
"""
    skill.write_text(body_only_names, encoding="utf-8")
    sibling.write_text(
        "`engine_rerouted: true` is not a measurement and not citable; `audit_only: "
        "true` is not citable; `measured: false` means cite nothing. Decided "
        "2026-10-04: the scorer is the primary, the slot was retired 2026-09-20.\n",
        encoding="utf-8")
    assert uptake_citability.skill_rule_violations(
        "foo", body_only_names, detail=sibling.read_text()) == [], \
        "the rule lives in the sibling the body points at, and that is allowed"
    # The sibling is what saves it, not concatenation: with the sibling gone the
    # same body is refused, and a sibling that names the keys without a verdict
    # saves nothing either.
    assert uptake_citability.skill_rule_violations("foo", body_only_names) != [], (
        "the body alone passes, so the sibling was never what this node measured")
    assert uptake_citability.skill_rule_violations(
        "foo", body_only_names,
        detail="`engine_rerouted`, `measured` and `audit_only` are keys.\n") != [], (
        "a sibling that names the keys without saying what they permit must not "
        "clear the rule")
    assert V.uptake_citability_errors(["skills/foo/SKILL.md"]) == [], (
        "the landing route must agree with the rule about a spilled skill")


# --------------------------------------------------------------------------- #
# #4177: the retention guard must refuse the overwrite, not the sentence about one.
#
# `reflection_archive.PROSE_WRITE` carried the past participle `written`, so the
# read-only `nightly-reflection-knowledge-analysis` — whose prose reports that
# `signals-latest.md` "was written at 04:12:30Z" and whose only access to that file
# is a `Read` — classified as a bound prose writer. The consequence landed here:
# `reflection_archive_errors` runs on every `skills/**/SKILL.md` a round touches, so
# `automod_vault_land` refused ANY round editing that skill, including the nightly
# knowledge-write route that owns its prose. The two nodes below are the pair: the
# guard still refuses the round that deletes an archive `cp`, and it no longer
# refuses one that merely edits a skill narrating somebody else's write. The live
# half of the second claim is the `live_vault` node after them, because the skill
# text is state no round controls.
# --------------------------------------------------------------------------- #

#: A prose writer of a live reflection report in the shape the guard accepts: read,
#: dated `cp` named with a UTC stamp, then the merge. Shaped like
#: `historical-knowledge-refresh`, the one live skill bound at this tier (#436).
_REFLECTION_SKILL_WITH_COPY = """---
name: foo
---
# foo

1. Read the live report: `Read(file_path="/home/alansrobotlab/lloyd-data/_pipeline/reflection/signals-latest.md")`.
   STAMP=$(date -u +%Y-%m-%d-%H%M) && cp /home/alansrobotlab/lloyd-data/_pipeline/reflection/signals-latest.md /home/alansrobotlab/lloyd-data/_pipeline/reflection/signals-latest-$STAMP.md
   Archive copied before this write: `signals-latest-$STAMP.md`.
2. **Consolidate the analysis:** Merge all analysis into `~/lloyd-data/_pipeline/reflection/signals-latest.md`.
"""

#: Same skill, the `cp` line removed — the edit that "tidies" a reflection skill and
#: takes away the only thing preserving a report under gitignored `_pipeline/`.
_REFLECTION_SKILL_WITHOUT_COPY = _REFLECTION_SKILL_WITH_COPY.replace(
    "   STAMP=$(date -u +%Y-%m-%d-%H%M) && cp /home/alansrobotlab/lloyd-data/"
    "_pipeline/reflection/signals-latest.md /home/alansrobotlab/lloyd-data/"
    "_pipeline/reflection/signals-latest-$STAMP.md\n",
    "",
)

#: A skill that reads the report and annotates when the producer wrote it. Compact
#: form of `_NARRATED_PROVENANCE` in tests/test_skill_reflection_archive.py, which
#: is where the two classifier legs are pinned; this node asks only what the lander
#: makes of the same text.
_REFLECTION_SKILL_NARRATED = """---
name: foo
---
# foo

Producer #38 owns that file: its dated copy is written there by the signals job
hours before this step runs, so nothing here preserves it.
- `/home/alansrobotlab/lloyd-data/_pipeline/reflection/signals-latest.md` was
  written at `04:12:30Z` (`date -u -r signals-latest.md +%FT%TZ`).
- When the body is wanted: `Read(file_path="/home/alansrobotlab/lloyd-data/_pipeline/reflection/signals-latest.md")`.
"""


def _skill(vault, body):
    (vault / "skills" / "foo" / "SKILL.md").write_text(body, encoding="utf-8")
    return "skills/foo/SKILL.md"


def test_deleting_a_dated_copy_step_from_a_reflection_skill_is_refused(vault):
    """Clause 5: the refusal this guard exists for, on the route that lands.

    Both halves are needed. An edit that leaves a governed skill overwriting
    `signals-latest.md` with no dated copy comes back refused and is reverted; the
    same skill with its `cp` intact is landable, which is what keeps the first
    assertion from being satisfied by a validator that refuses everything.
    """
    from scripts import reflection_archive

    assert _REFLECTION_SKILL_WITHOUT_COPY != _REFLECTION_SKILL_WITH_COPY, (
        "the mutation stopped matching the fixture — the round would land"
    )
    path = _skill(vault, _REFLECTION_SKILL_WITH_COPY)
    assert V.validate([path])[0] == [], (
        f"a compliant reflection writer must be landable: {V.validate([path])[0]}"
    )
    path = _skill(vault, _REFLECTION_SKILL_WITHOUT_COPY)
    assert reflection_archive.skill_rule_violations("foo", (
        _REFLECTION_SKILL_WITHOUT_COPY)) != [], (
        "the helper stopped seeing a deleted archive step, so nothing below can "
        "refuse the round that deletes one")
    errs = V.reflection_archive_errors([path])
    assert len(errs) == 1, (
        f"the round that deleted the archive `cp` was not refused: {errs}")
    assert "signals-latest" in errs[0] and "dated-copy archive step" in errs[0], errs[0]
    assert V.validate([path])[0] == errs, (
        "validate() no longer routes the retention rule into the refusal")


def test_editing_a_skill_that_only_narrates_a_write_is_not_refused(vault):
    """Clause 4's mechanism, gate-run: a reader is not refused for a reader's prose.

    The same route, the same validator, the opposite body — prose that states a
    write happened elsewhere. This node was red before `written` came out of
    `PROSE_WRITE`: the lander computed a missing archive step for a report the skill
    never overwrites, which is the block #4177 was filed against.
    """
    path = _skill(vault, _REFLECTION_SKILL_NARRATED)
    assert V.validate([path])[0] == [], (
        "a skill that only reads a reflection report was refused for having no "
        f"dated copy of it: {V.validate([path])[0]}"
    )


@pytest.mark.live_vault
def test_the_knowledge_analysis_skill_can_be_edited_by_a_vault_round():
    """Clause 4 on the real tree: the guard must stop blocking that one file.

    `reflection_archive_errors` reads `V.VAULT` — the same path `automod_vault_land`
    reads — so this is the refusal as the next round will meet it, not a paraphrase.
    Asserted against the live body rather than a fixture because the block was a
    property of that prose: while `written` stood in the regex, no round could land
    an edit to it, including the two nightly knowledge-write lands that most recently
    touched it (vault `7925d9f2f` 2026-11-15, `4c7e8473b` 2026-11-14).
    """
    from scripts import reflection_archive

    rel = "skills/nightly-reflection-knowledge-analysis/SKILL.md"
    live = V.VAULT / rel
    assert live.exists(), (
        f"{live} is the file #4177 is about; a run that could not read it proves "
        "nothing, so this is a failure and not a skip")
    body = live.read_text(encoding="utf-8")
    assert reflection_archive.skill_rule_violations(
        "nightly-reflection-knowledge-analysis", body) == [], (
        "the writer's entry point still refuses that skill")
    assert V.reflection_archive_errors([rel]) == [], (
        "automod_vault_land still refuses any round that edits "
        f"{rel}: {V.reflection_archive_errors([rel])}")


# --------------------------------------------------------------------------- #
# #2283: the agreement probe may not refuse a land on a node it cannot explain.
#
# Four real `vault_land` rows on 2026-10-06 — the last at ts 1791278737 — refused
# a land whose only path was a file no test in the tree reads, because two nodes
# of `tests/test_guardian_alert_retraction.py` lost ONE draw of the probe's
# selection and a single observation was written up as a disagreement with the
# prose. The refused rows also compared two vault mirrors copied four minutes
# apart, on a tree the guardian and the reflection writers edit continuously, so
# the A/B was never a controlled comparison.
#
# The shape of the fix, one node per clause: the proposed side is drawn TWICE
# serially and a node that loses one draw and wins the other goes to
# `flake_only_failures`; the two mirrors are copied back to back before the first
# child starts, with the gap between the copies on the report as `mirror_gap_s`;
# a refusal needs every proposed draw lost and every pre-land draw won, and a
# node that fails both sides (host `/tmp` inode pressure is the real instance) or
# a side whose second draw the budget cannot start is not a refusal; and the
# prose/code accusation appears only when a failing node's own file names a path
# this land commits.
# --------------------------------------------------------------------------- #

#: A file holding two flakes of the two different kinds, so one re-ask of one
#: file produces both dismissal lists. The parallel flaker is the existing
#: `GUARD_SRC_FLAKES` shape; the second node loses only the FIRST SERIAL DRAW —
#: the order dependence that broke #2271's land, reproduced deterministically.
#: It tells a draw from a parallel worker on `PYTEST_XDIST_WORKER`, which
#: `_run_selection` strips from a serial child's env and xdist sets in a worker,
#: and it counts draws in the probe's own `LLOYD_DATA`, which every draw of one
#: probe shares and no draw of the next one inherits.
DRAW_FLAKER_SRC = '''"""A vault-reading guard that flakes under parallelism and on the first draw."""
import os
from pathlib import Path


def test_a_guard_that_flakes_only_under_parallelism(request):
    v = Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))
    assert (v / "skills" / "foo" / "SKILL.md").exists()
    assert not hasattr(request.config, "workerinput"), "lost under xdist, not under this land"


def test_a_guard_that_loses_only_the_first_serial_draw():
    v = Path(os.environ.get("LLOYD_VAULT_ROOT") or (Path.home() / "obsidian"))
    assert (v / "skills" / "foo" / "SKILL.md").exists()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    seen = Path(os.environ["LLOYD_DATA"]) / "first-serial-draw"
    first = not seen.exists()
    seen.write_text("drawn\\n")
    assert not first, "lost on the first serial draw, not under this land"
'''

DRAW_FLAKER_PARALLEL_NODE = (
    "tests/test_draw_flaker.py::test_a_guard_that_flakes_only_under_parallelism")
DRAW_FLAKER_ORDER_NODE = (
    "tests/test_draw_flaker.py::test_a_guard_that_loses_only_the_first_serial_draw")

#: The prose half of the fake-driven nodes: HEAD states four, the proposal
#: states five, so a run can tell which side of the A/B it was handed by reading
#: the vault it was shown, exactly as the real child does.
SKILL_AT_FIVE = "---\nname: foo\n---\nstores: 5\n"


def _add_draw_flaker(tree: Path) -> None:
    """Commit the two-flake file into a fixture code tree."""
    (tree / "tests" / "test_draw_flaker.py").write_text(DRAW_FLAKER_SRC, encoding="utf-8")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "a guard with one parallel flake and one draw-order flake")


def _probe_here(tmp_path, tree, vault, **kw):
    """One probe over fixture trees, called the way `land()` calls it."""
    return VG.agreement(paths=list(kw.pop("paths", ["skills/foo/SKILL.md"])),
                        live_root=tree, live_vault=vault,
                        python=Path(sys.executable),
                        scratch_parent=tmp_path / "probe-scratch", **kw)


def _side_of(vault_root, landed: str = "skills/foo/SKILL.md") -> str:
    """Which side of the A/B a stood-in run was handed, judged on THIS land's path.

    Not from the directory name — `agreement` may rename its mirrors — and not from
    some file the land happens not to touch: the two mirrors differ on exactly the
    paths this land declares, so the answer is read off the landed path itself. Its
    bytes, where the land modifies a tracked file; its existence, where the land
    adds one. A detector keyed on anything else would call both mirrors the same
    side and score a one-sided A/B as a comparison.
    """
    p = Path(vault_root) / landed
    if not p.exists():
        return "pre-land"
    if landed == "skills/foo/SKILL.md":
        text = p.read_text(errors="replace")
        return "proposed" if "stores: 5" in text else "pre-land"
    return "proposed"


class _OffsetClock:
    """A real clock that has merely jumped forward by what the stood-in runs cost.

    `_SteppedClock` freezes time wherever a run has not pushed it, which is exactly what a
    budget-arithmetic test wants and exactly what a test that goes through `land()` cannot
    survive: `time.time` is one module-wide function, so a stopped clock stops
    `state.Lock`'s queue deadline, a subprocess timeout and the git calls with it. Adding
    an offset to the REAL clock keeps all of those monotonic and real while the probe still
    sees 296 s of its budget gone, which is the only fact the clause needs.
    """

    def __init__(self) -> None:
        self.off = 0.0

    def time(self) -> float:
        return _REAL_TIME() + self.off

    def advance(self, seconds: float) -> None:
        self.off += seconds


class _SteppedClock:
    """A `time` module stand-in that only moves when a stood-in run says so.

    The budget nodes need "the second draw could not start inside the remaining
    budget" to be a fact of arithmetic and not of how long `git worktree add`
    took on the day the suite ran. Each stood-in run advances it by a fixed
    amount; nothing else in `vault_guards` reads the clock.
    """

    def __init__(self) -> None:
        self.t = 0.0

    def time(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _draw_runs(monkeypatch, *, parallel_failed, proposed_draws, base_draws,
               clock: _SteppedClock | None = None, step: float = 150.0,
               landed: str = "skills/foo/SKILL.md", parallel_ran: int = 1,
               proposed_ran: list[int] | None = None,
               base_ran: list[int] | None = None,
               order: list[str] | None = None):
    """Stand in for pytest and answer each side from the bytes it was handed.

    `proposed_draws[i]` and `base_draws[i]` are the node ids the i-th serial draw of
    that side fails, and `proposed_ran[i]` / `base_ran[i]` (default 1) are how many
    nodes that draw reports it collected. A 0 there is a draw that launched and
    answered nothing, which is the answer no constant could express: the probe has to
    neither count it in `proposed_runs` nor re-ask into a verdict on it.

    A draw past a script is an assertion, not a silent empty answer: a probe that
    launched a third draw would otherwise be graded against a fabricated pass.

    `order`, when given, is what the caller's own spies append their labels to as
    well — the mirror test asserts the copies precede the first run, and that is only
    an assertion while every writer signs the same list. Returns the worker counts in
    call order.
    """
    counts = {"parallel": 0, "proposed": 0, "pre-land": 0}
    calls: list[int] = []
    log = order if order is not None else []

    def fake(python, tree, files, vault_root, data_root, mark, timeout, workers):
        side = "parallel" if workers > 1 else _side_of(vault_root, landed)
        counts[side] += 1
        calls.append(workers)
        log.append(f"run:{side}")
        if clock is not None:
            clock.t += step
        if side == "parallel":
            failed = list(parallel_failed)
            ran = parallel_ran
        else:
            script = proposed_draws if side == "proposed" else base_draws
            ran_script = (proposed_ran or []) if side == "proposed" else (base_ran or [])
            i = counts[side] - 1
            assert i < len(script), (
                f"the probe launched a {side} draw number {i + 1} past its "
                f"{len(script)} scripted draws")
            failed = list(script[i])
            ran = ran_script[i] if i < len(ran_script) else 1
        return {"ran": ran, "failed": failed,
                "note": "" if ran else "no tests ran (collection answered nothing)",
                "seconds": 0.01, "files": list(files), "workers": workers,
                "excerpt": "", "argv_tail": ""}

    # `tests/conftest.py` sets the probe's nesting flag for the whole suite, and
    # these nodes ARE the probe.
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)
    monkeypatch.setattr(VG, "_run_selection", fake)
    monkeypatch.setattr(VG, "_parallel_workers", lambda python: (2, ""))
    return calls


def _disagreement_vault(vault) -> None:
    """Vault at HEAD says four, working tree (the land) says five."""
    _prose(vault, SKILL_AT_FOUR, commit=True)
    _prose(vault, SKILL_AT_FIVE)


def test_a_node_scoped_re_ask_ledges_its_scope_and_both_denominators(
        tmp_path, vault, guard_tree, monkeypatch):
    """#5013 clauses 3 and 4: at what scope a re-ask drew, and over how much.

    Two nodes failing in ONE file. That is the discriminating shape: the node-scoped draw
    names 2 command-line arguments spanning 1 file, and the file-scope witness beside it
    names 1 argument spanning the same 1 file. Before #5013 the row carried neither
    number — the report had `files` and `_run_selection` had computed `targets` for both
    draws (`vault_guards.py:840`) and the projection dropped `files` and never had
    `targets` — so the row's two draw blocks were byte-identical apart from their seconds,
    and an 84-argument draw over 22 files read exactly like a 22-file draw.

    `agreement` runs for real over the fixture tree with only the pytest children stood
    in, and `_budget_runs`' fake splits the arguments it is handed through the producer's
    own `_failing_files`, so `files` and `targets` are computed by the code that computes
    them in production rather than by a copy of the rule here.
    """
    _disagreement_vault(vault)
    two_in_one = ["tests/test_guard.py::test_the_first_count",
                  "tests/test_guard.py::test_the_second_count"]
    re_asked = _budget_runs(monkeypatch,
                            parallel={"seconds": 40.0, "failed": two_in_one},
                            re_ask=[{"seconds": 3.0}, {"seconds": 2.0}],
                            queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-such-ledger.jsonl")
    assert rep["refuse"] is False, rep["reason"]
    assert rep["parallel_only_failures"] == two_in_one, rep
    assert rep["retry_scope"] == "node", rep
    assert re_asked[0] == two_in_one, re_asked
    assert re_asked[1] == ["tests/test_guard.py"], re_asked
    assert rep["parallel_retry"]["targets"] == 2, rep
    assert rep["parallel_retry"]["files"] == 1, rep

    row = V._guards_row(rep)
    assert row["retry_scope"] == "node", row
    assert row["parallel_retry"] == {"ran": 1, "failed": 0, "workers": 1,
                                     "seconds": 3.0, "files": 1, "targets": 2}, row
    assert row["parallel_retry_2"] == {"ran": 1, "failed": 0, "workers": 1,
                                       "seconds": 2.0, "files": 1, "targets": 1}, row
    assert row["parallel_retry"]["targets"] != row["parallel_retry"]["files"], (
        "`targets` over `files` IS the node scope, stated a second time in the numbers a "
        "cost question is asked in: a reader holding this row and no source sees 2 "
        "arguments re-run over 1 file, not 2 whole files re-run twice")


def test_a_probe_that_never_re_asked_leads_no_scope_marker():
    """#5013 clause 3's absence half: a probe that did not re-ask says so by saying less.

    `retry_scope` is set by the report only on the re-ask path (`agreement`'s
    `report["retry_scope"]`) — the nodes above pin that on the report, and this one pins
    the projection that must not invent it —
    so a green parallel run — the overwhelmingly common row — must not grow the key. A
    marker that were present everywhere would stop being the thing that distinguishes a
    node-scoped re-ask from a file-scoped one from no re-ask at all, which is the only
    reason to put it on the row.
    """
    green = V._guards_row({"state": "checked", "refuse": False, "seconds": 12.0,
                           "budget": 300.0, "budget_origin": "fallback",
                           "reason": "green against the vault as proposed",
                           "candidate": {"ran": 5, "failed": [], "seconds": 11.0,
                                         "files": 3, "workers": 4}})
    assert "retry_scope" not in green, green
    assert "parallel_retry" not in green and "parallel_retry_2" not in green, green
    assert green["budget_origin"] == "fallback", green
    assert "budget_clamped" not in green, green


def test_a_real_landing_ledges_the_capped_grant_and_the_re_ask_scope(
        tmp_path, vault, guard_tree, monkeypatch, probed):
    """#5013 clause 5: the row APPENDED to the ledger, not the dict `land()` hands back.

    `land()` projects the report once and then forgets it, so a key that reaches the
    returned dict and not the file is precisely the failure this item is about: the re-ask
    scope was set on every report that re-asked and reached no row, which is why the two
    landings of 2026-12-08 after #5009 carry a re-ask that cannot say its scope. So this
    node goes through a real `land()` with a real probe and then reads the promotions
    ledger back off disk.

    The budget the probe derives is CAPPED, which needs a ledger of drawn costs as the
    derivation's input. #5013's triage read the live ledger on 2026-12-08 and got a 724.7 s
    parallel draw with a 111.1 s re-ask, deriving 1169.1 s of need against the 900.0 s
    ceiling then in force — a grant truncated by 269.1 s, with `budget: 900.0` the only
    figure the row carried. #5121 raised the ceiling to 1200.0 s, so THAT single row would
    now fit and the node would be reading an uncapped land; the ledger below therefore
    carries a re-ask mean fatter than anything it measured — 205.55 s, deriving
    1,546.9 s — so the cap still binds and this node still tests a capped land — with `budget_derived` now on the row beside the grant, which is the half of
    #5013's complaint #5121 closes: the seconds the ceiling refused used to require
    re-running the derivation by hand to recover. Re-reading the live ledger hours later the
    same day the serial mean had drifted to 113.0 s and the derivation to 1176.7 s, which is
    the point — the need moves and the ceiling is a constant, so only the row can say which
    side of the cap a given land landed on. What this node pins is the fixture's arithmetic.
    The probe's OWN children are stood in for at 200 s + 10 s + 10 s of charged clock, so the
    land spends real seconds on git and the mirrors without waiting on a budget it does not
    need.
    """
    _disagreement_vault(vault)
    _budget_runs(monkeypatch, parallel={"seconds": 200.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 10.0}, {"seconds": 10.0}],
                 queue_wait_s=0.0, real_clock=True)
    # One drawn row: the widest parallel draw on the live ledger (724.7 s, 2026-12-08) with
    # a re-ask mean of 205.55 s, deriving 724.7 + 4 x 205.55 = 1,546.9 s against the
    # 1,200.0 s ceiling #5121 raised. The mean that day was 111.1 s, which derived
    # 1,169.1 s and would now FIT inside the raised ceiling — so this fixture's mean is
    # deliberately fatter than any row #5013 measured, to keep this the capped land it is
    # here to test now that the cap has moved. One row, so the derived figure is that
    # row's own however several rows would be aggregated.
    probed(guard_tree, vault,
           budget_ledger=_budget_ledger(tmp_path, [_drawn_row(724.7, 205.55)],
                                        name="capped.jsonl"))
    before = len(_events("vault_land"))
    out = V.land(["skills/foo/SKILL.md"], "#5013 the capped grant is on the row",
                 item_id=None)
    assert out["ok"], out
    returned = out["guards"]
    assert returned["budget_clamped"] is True, returned
    assert returned["retry_scope"] == "node", returned

    rows = _events("vault_land")
    assert len(rows) == before + 1, "exactly one row, appended to the ledger"
    row = rows[-1]["guards"]
    assert rows[-1]["paths"] == ["skills/foo/SKILL.md"], rows[-1]
    assert row["budget"] == VG.PROBE_BUDGET_CEILING_S, row
    assert row["budget_derived"] == pytest.approx(724.7 + 4 * 205.55), row
    assert row["budget_derived"] > row["budget"], row
    assert row["budget_clamped"] is True, (
        "the ceiling refused part of the need this ledger measured, and the row has to say "
        "so — and with #5121's `budget_derived` beside the grant, a reader no longer has to "
        "re-run the derivation to know how much of it was refused")
    assert row["budget_origin"] == "derived", row
    assert "budget_source" not in row, row
    assert row["retry_scope"] == "node", row
    assert row["parallel_retry"]["targets"] == 1, row
    assert row["parallel_retry"]["files"] == 1, row
    assert row == returned, (
        "the appended row and the dict `land()` hands back are one projection of one "
        "report — which is the whole point of the clause: a key that reached the dict and "
        "not the file is the defect this item is about, and `retry_scope` was exactly that "
        "for every report that re-asked until #5013")


def test_a_node_that_loses_one_serial_draw_and_wins_the_next_is_a_flake_not_a_refusal(
        tmp_path, vault, guard_tree, monkeypatch):
    """Clause 1, over real children. One draw lost and one won is a flake.

    The two flakes are in one file so the probe's own re-ask of that file
    produces both kinds of dismissal: the parallel flaker passes every serial
    draw and the draw-order flaker loses the first and wins the second. Neither
    is a disagreement with the prose, so nothing here may reach the pre-land
    side, and both names have to be on the row.
    """
    _two_workers(monkeypatch)
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    _add_draw_flaker(guard_tree)
    _prose(vault, "---\nname: foo\ndescription: the same four stores.\n---\nstores: 4\n")
    rep = _probe_here(tmp_path, guard_tree, vault,
                      paths=["skills/foo/SKILL.md"])
    assert rep["state"] == "checked" and rep["refuse"] is False, rep["reason"]
    assert rep["flake_only_failures"] == [DRAW_FLAKER_ORDER_NODE], rep
    assert rep["parallel_only_failures"] == [DRAW_FLAKER_PARALLEL_NODE], rep
    assert rep["proposed_runs"] == 2, rep
    assert "baseline" not in rep, (
        "nothing survived both proposed draws, so the pre-land side never ran")
    assert DRAW_FLAKER_ORDER_NODE in str(rep["reason"]), rep["reason"]
    row = V._guards_row(rep)
    assert row["flake_only_failures"] == [DRAW_FLAKER_ORDER_NODE], row
    assert row["proposed_runs"] == 2, row


def test_the_pre_land_mirror_is_copied_before_the_first_run_and_the_gap_is_ledged(
        tmp_path, vault, monkeypatch):
    """Clause 2. The A/B is only a comparison if both sides' bytes are one moment.

    `agreement` mirrored the vault for the proposed run, ran ~222 s of tests on
    the refused row, and only then copied the "before" mirror — on a tree the
    guardian and the reflection writers edit continuously, so anything that
    stopped failing inside those minutes was charged to the land. The order is
    the whole clause: copy, copy, then launch.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    calls: list[str] = []
    real_copy = VG._copy_vault
    real_baseline = VG.baseline_vault

    def spy_copy(dest, live_vault):
        calls.append("copy")
        return real_copy(dest, live_vault)

    def spy_baseline(dest, live_vault, paths):
        calls.append("baseline")
        return real_baseline(dest, live_vault, paths)

    monkeypatch.setattr(VG, "_copy_vault", spy_copy)
    monkeypatch.setattr(VG, "baseline_vault", spy_baseline)
    _draw_runs(monkeypatch, parallel_failed=[], proposed_draws=[], base_draws=[],
               order=calls)
    rep = _probe_here(tmp_path, tree, vault)
    # The exact order, from the one list every writer signed: the proposed mirror,
    # then the pre-land build — whose second `copy` is `baseline_vault` mirroring the
    # live vault before it puts this land's paths back — and only then the first
    # child. An assertion about absence in a list only two writers touch would have
    # passed with the runs first, which is the shape this clause exists to forbid.
    assert calls == ["copy", "baseline", "copy", "run:parallel"], calls
    assert rep["state"] == "checked", rep
    assert isinstance(rep["mirror_gap_s"], float) and rep["mirror_gap_s"] >= 0.0, rep
    assert V._guards_row(rep)["mirror_gap_s"] == rep["mirror_gap_s"]


def _mirror_head(mirror: Path) -> tuple[list[str], str]:
    """(paths in HEAD's commit, HEAD's subject) of one vault mirror.

    Read with `git`, because every question below is a history question — the whole of
    #3367 is that a mirror of working-tree bytes has no history in which the proposal
    exists.
    """
    def run(*args):
        r = subprocess.run(("git", "-C", str(mirror), *args), capture_output=True,
                           text=True)
        assert r.returncode == 0, f"git {' '.join(args)}: {r.stderr.strip()[:200]}"
        return r.stdout.strip()

    return (run("show", "--name-only", "--format=", "HEAD").splitlines(),
            run("log", "-1", "--format=%s", "HEAD"))


def _mirror_view(mirror: Path, declared: list[str]) -> dict:
    """Each declared path on one mirror: (bytes on disk, bytes in its HEAD).

    `None` for HEAD means the mirror's history has no such path at all — which is what
    HEAD looks like for a note this land is creating, and what the pre-land mirror has
    to keep looking like while the proposed one moves ahead of it.
    """
    out = {}
    for rel in declared:
        probe = mirror / rel
        shown = subprocess.run(("git", "-C", str(mirror), "show", f"HEAD:{rel}"),
                               capture_output=True, text=True)
        out[rel] = {"tree": (probe.read_text(encoding="utf-8") if probe.is_file()
                             else None),
                    "head": shown.stdout if shown.returncode == 0 else None}
    return out


def _new_note(vault: Path) -> str:
    """A declared path the live vault has NEVER committed: a first-ever section."""
    rel = "knowledge/research/2026-04-06-sim-to-real-robotics.md"
    (vault / "knowledge" / "research").mkdir(parents=True, exist_ok=True)
    (vault / rel).write_text(
        "# Sim-to-real robotics\n\nAn open question, unanswered.\n\n"
        "## Measured in Lloyd (2026-10-26)\n\n"
        "- Warp cost fell 4.1x. Closes #3367, the item this note filed.\n",
        encoding="utf-8")
    return rel


def test_the_proposed_mirror_carries_the_proposal_as_a_commit_before_any_run(
        tmp_path, vault, monkeypatch):
    """#3367 clause 1: the proposed mirror holds the proposal as a real commit of exactly
    the declared paths under the land's own message, made before the first selection run.

    The route used to hand the probe a `cp -a` mirror and judge a proposal that lived
    only in its working tree. A guard that decides from the vault's HISTORY could not see
    it: `tests/test_measured_in_lloyd_pointer.py`'s `_heading_write` is
    `git log -1 -S"## Measured in Lloyd"`, and for a first-ever section the ONLY commit
    that can ever answer it is the one this land has not made yet. #3366 died that way at
    2026-10-26T07:59:25Z — the probe's only green path was an operation the route refuses
    to perform before judging (#1752/#1753's class).

    The commit is the object the land is about to put on `~/obsidian`, so the guard reads
    the provenance the section will actually carry. It goes in between the two mirrors
    coming down and the first child starting: a child that ran while the proposal was
    still loose bytes is the same unanswered question, and a commit made later widens the
    window #2283 closed.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)                      # the vault's HEAD says four stores
    _prose(vault, SKILL_AT_FIVE)                    # and this land proposes five
    rel_note = _new_note(vault)
    paths = ["skills/foo/SKILL.md", rel_note]
    message = "#3367 commit the proposal into the mirror the probe reads"
    live_head = lambda: subprocess.run(
        ("git", "-C", str(vault), "rev-parse", "HEAD"),
        capture_output=True, text=True).stdout.strip()
    head_before = live_head()

    order: list[str] = []
    seen: dict = {}
    real_copy, real_commit = VG._copy_vault, VG.commit_proposal

    def spy_copy(dest, live):
        order.append(f"copy:{dest.parent.name}")
        return real_copy(dest, live)

    def spy_commit(mirror, declared, msg):
        order.append("commit")
        out = real_commit(mirror, declared, msg)
        files, subject = _mirror_head(mirror)
        seen.update(declared=list(declared), msg=msg, out=out, files=files,
                    subject=subject, view=_mirror_view(mirror, list(declared)),
                    loose=subprocess.run(
                        ("git", "-C", str(mirror), "status", "--porcelain"),
                        capture_output=True, text=True).stdout.strip())
        return out

    # A clean probe: nothing fails, so each side is answered by its first draw. The
    # stand-in is wrapped rather than replaced so its launches land in `order` too —
    # "before any run" is only pinned if a run is observable.
    _draw_runs(monkeypatch, parallel_failed=[], proposed_draws=[[]], base_draws=[[]])
    real_sel = VG._run_selection
    monkeypatch.setattr(VG, "_run_selection",
                        lambda *a, **k: (order.append("run"), real_sel(*a, **k))[1])
    monkeypatch.setattr(VG, "_copy_vault", spy_copy)
    monkeypatch.setattr(VG, "commit_proposal", spy_commit)
    rep = _probe_here(tmp_path, tree, vault, paths=paths, message=message)

    assert "run" in order, "the probe launched no selection run at all"
    assert order.index("commit") < order.index("run"), (
        f"a selection run read the mirror before the proposal was committed to it: {order}")
    assert order[:3] == ["copy:home-proposed", "copy:home-head", "commit"], (
        f"both mirrors come down first, so the commit cannot widen the A/B gap #2283 "
        f"closed: {order}")

    assert seen["declared"] == paths, "the commit is of exactly the declared paths"
    assert seen["out"]["ok"] is True and seen["out"]["sha"], seen["out"]
    assert seen["subject"] == message, (
        f"the mirror commit carries the land's own message, which is the only place a "
        f"guard can check a section's citation against: {seen['subject']!r}")
    assert sorted(seen["files"]) == sorted(paths), seen["files"]
    assert seen["loose"] == "", f"the proposal left loose bytes: {seen['loose']!r}"
    assert seen["view"]["skills/foo/SKILL.md"] == {"tree": SKILL_AT_FIVE,
                                                   "head": SKILL_AT_FIVE}, seen["view"]
    assert seen["view"][rel_note]["head"] == seen["view"][rel_note]["tree"] is not None, (
        f"the new note must reach the mirror's history, not only its bytes: "
        f"{seen['view'][rel_note]}")
    assert rep["proposal_commit"]["ok"] is True, rep
    assert rep["state"] == "checked", rep["reason"]
    assert live_head() == head_before, (
        "the probe committed into the LIVE vault. The mirror is the only tree it may "
        "write: `~/obsidian` is being edited by the guardian, the reflection writer and "
        "the backlog writers while this runs")


def test_the_pre_land_mirror_still_holds_head_bytes_once_the_proposal_is_committed(
        tmp_path, vault, monkeypatch):
    """#3367 clause 4: committing the proposal changes ONE mirror, and the A/B still works.

    The pre-land mirror must still show every declared path at HEAD's bytes and hold
    NOTHING where HEAD has no such path. The new note is the case that matters: a file
    copied into both mirrors and committed into only one would look "already deleted" on
    the base side, every guard would answer the same on both sides, and the probe would
    report agreement about an edit it never compared.

    So the assertion is the A/B itself — a node red against the proposal and green
    against HEAD still refuses, named, over one parallel run and one draw per side. The
    commit is what #3367 added; the refusal is what it must not have cost.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    _prose(vault, SKILL_AT_FIVE)                    # the proposal, uncommitted
    rel_note = _new_note(vault)
    paths = ["skills/foo/SKILL.md", rel_note]

    bases: list[Path] = []
    seen: dict = {}
    real_base, real_commit = VG.baseline_vault, VG.commit_proposal

    def spy_base(dest, live, declared, **kw):
        bases.append(dest)
        return real_base(dest, live, declared, **kw)

    def spy_commit(mirror, declared, msg):
        out = real_commit(mirror, declared, msg)
        # Read both mirrors AFTER the commit: the question is whether the commit
        # stopped at the proposed side, so a view taken before it would show two
        # identical mirrors and prove nothing either way.
        seen["proposed"] = _mirror_view(mirror, list(declared))
        seen["base"] = _mirror_view(bases[-1], list(declared))
        return out

    monkeypatch.setattr(VG, "baseline_vault", spy_base)
    monkeypatch.setattr(VG, "commit_proposal", spy_commit)
    # The disagreement #2036 exists to catch, scripted as the rest of this module
    # scripts it: red on the proposed side's draw, green on the pre-land side's.
    _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
               proposed_draws=[[COUNT_NODE], [COUNT_NODE]],
               base_draws=[[], []])
    rep = _probe_here(tmp_path, tree, vault, paths=paths,
                      message="#3367 a vault edit that genuinely breaks the guard")

    m = seen["base"]
    assert m["skills/foo/SKILL.md"] == {"tree": SKILL_AT_FOUR, "head": SKILL_AT_FOUR}, m
    assert m[rel_note] == {"tree": None, "head": None}, (
        f"HEAD has no such note, so the pre-land mirror may not carry one either: "
        f"{m[rel_note]}")
    p = seen["proposed"]
    assert p["skills/foo/SKILL.md"] == {"tree": SKILL_AT_FIVE, "head": SKILL_AT_FIVE}, p
    assert p[rel_note]["head"] == p[rel_note]["tree"] is not None, p[rel_note]
    assert p["skills/foo/SKILL.md"]["tree"] != m["skills/foo/SKILL.md"]["tree"], (
        "both mirrors hold the same skill prose, so the A/B compared one vault with "
        "itself and any agreement it reported would have been vacuous")

    assert rep["state"] == "checked" and rep["refuse"] is True, rep["reason"]
    assert rep["nodes"] == [COUNT_NODE], rep
    assert rep["proposed_runs"] == 2 and rep["baseline_runs"] == 2, rep


def test_a_draw_that_collected_nothing_is_not_counted_as_a_draw_and_never_refuses(
        tmp_path, vault, monkeypatch):
    """Clause 3's empty-draw half: a draw that ran nothing observed nothing.

    `proposed_runs` counts draws that ANSWERED, so a draw whose collection came back
    empty is not a pass to be counted and not a verdict to be built on. The 0 has to
    survive onto the row too: a projection that writes the count only `if count:`
    would report the key absent, which is what a side that never ran looks like.

    Both #2521 draws are scripted empty, because under the reserved allowance a null
    first draw no longer stops the side: the probe asks every draw it owes and counts
    none of them, rather than spending one bounded draw and calling the side answered.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
               proposed_draws=[[COUNT_NODE], [COUNT_NODE]], base_draws=[],
               proposed_ran=[0, 0])
    rep = _probe_here(tmp_path, tree, vault)
    assert rep["refuse"] is False, rep
    assert rep["proposed_runs"] == 0, rep
    assert "baseline" not in rep, rep
    assert "answered nothing" in str(rep["reason"]), rep["reason"]
    assert "cannot be attributed" in str(rep["reason"]), rep["reason"]
    assert V._guards_row(rep)["proposed_runs"] == 0, V._guards_row(rep)


def test_only_a_node_that_loses_every_draw_of_its_side_refuses_and_the_row_says_how_many(
        tmp_path, vault, monkeypatch):
    """Clause 3. Two draws lost, two draws won, and both counts on the row."""
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    calls = _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
                       proposed_draws=[[COUNT_NODE], [COUNT_NODE]],
                       base_draws=[[], []])
    rep = _probe_here(tmp_path, tree, vault)
    assert rep["state"] == "checked" and rep["refuse"] is True, rep["reason"]
    assert rep["nodes"] == [COUNT_NODE], rep
    assert rep["proposed_runs"] == 2 and rep["baseline_runs"] == 2, rep
    assert calls == [2, 1, 1, 1, 1], (
        f"one parallel run, two proposed draws and two pre-land draws: {calls}")
    row = V._guards_row(rep)
    assert row["proposed_runs"] == 2 and row["baseline_runs"] == 2, row
    assert row["refuse"] is True, row


def test_a_node_that_fails_the_pre_land_draws_too_is_the_box_and_not_the_land(
        tmp_path, vault, monkeypatch):
    """Clause 3's other half: a node red on BOTH sides cannot be this land's.

    The real instance is host `/tmp` inode pressure — at 81 % used the guardian
    alert pair fails wherever it runs, and the probe charged it to an unread new
    file. Naming the ids is not decoration: the owed check reads them off the
    row.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
               proposed_draws=[[COUNT_NODE], [COUNT_NODE]],
               base_draws=[[COUNT_NODE], [COUNT_NODE]])
    rep = _probe_here(tmp_path, tree, vault)
    assert rep["refuse"] is False, rep
    assert rep["proposed_runs"] == 2 and rep["baseline_runs"] == 2, rep
    assert "pre-existing" in str(rep["reason"]), rep["reason"]
    assert rep["pre_existing"] == [COUNT_NODE], rep
    assert V._guards_row(rep)["pre_existing"] == [COUNT_NODE], rep


@pytest.mark.parametrize("side,timeout", [("proposed", 200.0), ("pre-land", 600.0)],
                         ids=["proposed-draw-2-starved", "pre-land-draw-2-starved"])
def test_a_second_draw_the_budget_cannot_start_is_never_a_refusal(
        tmp_path, vault, monkeypatch, side, timeout):
    """Clause 3's budget half, on each side, with the clock stepped by hand.

    Each stood-in run spends 150 s of the probe's own budget, so at 200 s the
    proposed side gets one draw and no second, and at 600 s the pre-land side
    gets one draw and no second. Both are the same non-refusal: the failure
    could not be attributed, which is the honest answer and not a green light.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    clock = _SteppedClock()
    # Only the side being starved needs a scripted draw past the first.
    draws = {"proposed": [[COUNT_NODE]] if side == "proposed" else [[COUNT_NODE], [COUNT_NODE]],
             "pre-land": [[]] if side == "pre-land" else [[COUNT_NODE], [COUNT_NODE]]}
    monkeypatch.setattr(VG, "time", clock)
    _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
               proposed_draws=draws["proposed"], base_draws=draws["pre-land"],
               clock=clock)
    rep = _probe_here(tmp_path, tree, vault, timeout=timeout)
    assert rep["refuse"] is False, rep
    assert "could not be attributed" in str(rep["reason"]), rep["reason"]
    if side == "proposed":
        assert rep["proposed_runs"] == 1, rep
        assert "baseline" not in rep, rep
    else:
        assert rep["proposed_runs"] == 2 and rep["baseline_runs"] == 1, rep


@pytest.mark.parametrize("landed,explained", [
    ("skills/foo/SKILL.md", True),
    ("backlog/data/2026-10-06.probe-canary.md", False),
], ids=["a-failing-test-reads-the-landed-path", "no-failing-test-reads-it"])
def test_the_prose_accusation_appears_only_when_a_failing_test_file_names_a_landed_path(
        tmp_path, vault, monkeypatch, landed, explained):
    """Clause 4. The four real refusals accused prose nobody had changed.

    `refusal_text` appended "The prose states something the code does not do" to
    every refusal, including the four that named a guardian-alert pair whose
    whole world is `tmp_path` and which cannot read a vault path at all. The
    accusation is now a claim about evidence: a failing node's own file names a
    path this land commits, or the disagreement is reported as unexplained.
    """
    tree = make_guard_tree(tmp_path / "tree")
    _disagreement_vault(vault)
    if landed != "skills/foo/SKILL.md":
        # `land()` is called with the edit already written into the working tree, so
        # an added path is a file that exists there and nowhere in HEAD — which is
        # the only difference between the two mirrors for a land like this one.
        (vault / landed).parent.mkdir(parents=True, exist_ok=True)
        (vault / landed).write_text("a note no test in the tree reads\n", encoding="utf-8")
    _draw_runs(monkeypatch, parallel_failed=[COUNT_NODE],
               proposed_draws=[[COUNT_NODE], [COUNT_NODE]], base_draws=[[], []],
               landed=landed)
    rep = _probe_here(tmp_path, tree, vault, paths=[landed])
    assert rep["refuse"] is True, rep["reason"]
    accusation = "The prose states something the code does not do"
    text = VG.refusal_text(rep)
    if explained:
        assert accusation in text, text
    else:
        assert accusation not in text, text
        assert "could not be attributed" in text, text
        assert COUNT_NODE in text, text
        assert landed in text, text


def test_no_comment_in_the_probe_claims_the_tests_lock_makes_the_mirrors_one_moment():
    """Clause 5. The comment promised a property the lock does not give.

    `agreement` said the tests lock made "the two mirrors … witnesses of one
    moment"; `_wait_for_tests_slot` holds the gate's `tests` slot, which is about
    cores, while `~/obsidian` keeps being written by the guardian, the reflection
    writer and the backlog writers. A comment that names a guarantee the code
    does not provide is the reason the A/B went unchallenged for four refusals.
    """
    src = (repo() / "scripts" / "automod" / "vault_guards.py").read_text(encoding="utf-8")
    assert "witnesses of one moment" not in src
    for hit in re.finditer("one moment", src):
        window = src[max(0, hit.start() - 300):hit.end() + 300].lower()
        assert "lock" not in window, (
            f"a sentence about the mirrors being one moment sits inside a sentence "
            f"about the lock: {window!r}")
    assert "mirror_gap_s" in src, "the measurement replaced the claim"


# ── #2317: an autonomy description quoting a constant's old value ────────────
#
# `autonomy/79-retention-sweep.md` quotes `LEDGER_ARCHIVE_AGE_DAYS` from
# `scripts/groundskeeper/retention-sweep.py` by hand. `01dea8bc` moved that constant
# from 30 to 14 and the description went on saying the old number for three weeks,
# repaired only under #2098 — the third fix of that one file's prose after #1573 and
# #1734. `VG.agreement` could not have refused it: a pytest-delta probe refuses a
# land only when some node already reads BOTH sides, and no node read the
# description's numbers (which is the sentence in `vault_guards.py` that names why
# this rail exists at all).

#: The constant these three nodes move, named exactly as the real script spells it
#: so a rename of the real one cannot leave these nodes quietly asserting nothing.
WINDOW = "LEDGER_ARCHIVE_AGE_DAYS"

TASK_CLEAN = f"""---
id: 1
status: up_next
description: Sweep the ledger; {WINDOW} (14) is the window.
---

{CONTRACT}

# task
"""

TASK_STALE = f"""---
id: 1
status: up_next
description: Sweep the ledger; {WINDOW} (90) is the window.
---

{CONTRACT}

# task
"""


def _tree_stub(tmp_path, monkeypatch, value: int) -> Path:
    """A checkout whose only `^NAME = <int>` is `WINDOW = value`, as `LLOYD_HOME`.

    Hermetic on purpose (#1750): a node that scraped the live `~/lloyd` would pass or
    fail with whoever currently held `LEDGER_ARCHIVE_AGE_DAYS` at what value, and a
    round that moved the real constant would see the pre-move tree instead of itself.
    No `.git`, so `tree_constants` takes its walk branch on a directory this test
    owns.
    """
    root = tmp_path / "stub-checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "retention-sweep.py").write_text(f"{WINDOW} = {value}\n")
    monkeypatch.setattr(V, "LLOYD_HOME", root)
    return root


def test_a_land_whose_description_quotes_a_stale_constant_is_refused(vault, tmp_path,
                                                                     monkeypatch):
    """The refusal names the constant and BOTH numbers, and reverts the tree.

    The tree here is the fixture's 14 and the prose says 90 — the shape #2043 left
    behind, with the two sides the other way round. Naming only "disagrees" would
    send the author to grep the script for a number the refusal already had.
    """
    _tree_stub(tmp_path, monkeypatch, 14)
    (vault / "autonomy" / "1-task.md").write_text(TASK_STALE)
    with pytest.raises(V.VaultRoundError, match="validation failed") as e:
        V.land(["autonomy/1-task.md"], "stale window")
    assert WINDOW in str(e.value) and "90" in str(e.value) and "14" in str(e.value)
    # Reverted: the tree is back at the base commit's text, and the refusal is on
    # the row rather than only in the raised message.
    assert (vault / "autonomy" / "1-task.md").read_text() == (
        SEED_TASK_TEXT)
    row = _events("vault_land")[-1]
    assert row["ok"] is False and any(WINDOW in x for x in row["errors"]), row


def test_the_same_description_naming_the_trees_value_lands(vault, tmp_path, monkeypatch):
    """Green half: 14 in the prose against 14 in the tree is not a finding.

    Pinned beside the red one because a rail that refuses every land is indistinguishable
    from this one at the top of a nightly run, and the writers who route around it are
    the failure mode this module's own docstrings keep naming.
    """
    _tree_stub(tmp_path, monkeypatch, 14)
    (vault / "autonomy" / "1-task.md").write_text(TASK_CLEAN)
    res = V.land(["autonomy/1-task.md"], "correct window")
    assert res["ok"] is True and res["commit"], res
    assert f"{WINDOW} (14)" in (vault / "autonomy" / "1-task.md").read_text()


def test_an_activity_log_land_that_keeps_the_description_correct_is_not_refused(
        vault, tmp_path, monkeypatch):
    """The description is the only input, so a body change cannot trigger the rail.

    The appended line quotes the constant as 90 — a number the tree does not have — in
    the Activity Log, where it is history rather than a claim about the window: exactly
    what a nightly run did, not what the task is prompted to do. `app/autonomy
    ._build_task_prompt` hands the model the front-matter `description`, so that is the
    only text this check reads, and `status:` (which this land does not change) is run
    state the same argument covers.
    """
    _tree_stub(tmp_path, monkeypatch, 14)
    (vault / "autonomy" / "1-task.md").write_text(TASK_CLEAN)
    assert V.land(["autonomy/1-task.md"], "correct window")["ok"] is True
    (vault / "autonomy" / "1-task.md").write_text(
        TASK_CLEAN + f"\n## Activity Log\n\n- ran with {WINDOW} (90) and deleted 11\n")
    res = V.land(["autonomy/1-task.md"], "activity note")
    assert res["ok"] is True and res["commit"], res["errors"]


# ── #2263: a grader that could not grade is a verdict-shaped failure ─────────
#
# Three `vault_review` rows diverged after #2240's string caps went live on
# 2026-10-05T17:55Z — item 2260 at 2026-10-06T01:31:39Z, 2287 at 2026-10-06T13:39:20Z,
# 2325 at 2026-10-07T02:59:59Z — each recorded `kind: skipped` with `clauses: []`
# and `blocking: false`, and each land then committed with `review: skipped` and
# `landing_clauses: []` and `ok: true`. Item 2260's vault half reached main at
# `ea9be106` with no verdict recorded, and the item closed on the turn's own
# self-report six minutes later. These tests pin the two seams that let that
# happen: what `_vault_review` passes through, and what `land` refuses.

from scripts.automod import review as RV


def _vault_head(v) -> str:
    """HEAD of the vault fixture GIVEN — the `vault` fixture monkeypatches
    `vault_round.VAULT_DIR` to a tmp dir, so a module-level path here would be
    the real vault."""
    return subprocess.run(["git", "-C", str(v), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def _ev(**kw) -> None:
    """A ledger row the way triage writes one: `item_contract` reads the SURFACE
    from the confirmed verdict, and `write_item` writes only the clauses."""
    S.append_event({"event": "backlog_triage", **kw})


DIVERGED_2260 = ("grader generation diverged answering clause(s) 1, 2, 3 "
                 "(call 1 of 2): finalizer failed: generation diverged at 8192 tokens "
                 "— every field this schema admits is capped")
MIXED_ABSTENTION = "item #613 is a `mixed` surface; its clauses are the code gate's"
SIX = [f"clause {i} of a six-clause vault contract" for i in range(1, 7)]


def _write_six_clause_item(items, item_id: int = 610) -> None:
    write_item(items, item_id, SIX)


def _rows(event: str, item_id: int) -> list[dict]:
    return [e for e in _events(event) if e.get("item_id") == item_id]


def test_a_diverged_vault_review_is_recorded_blocking(vault, items, monkeypatch):
    """#2263 clause 3, on the `#2260` answer verbatim. Before this, the row that
    divergence wrote was indistinguishable from a caller with no grader wired:
    `kind: skipped`, `blocking: false`, and a land that went ahead beside it."""
    _write_six_clause_item(items)
    monkeypatch.setattr(V, "GRADER", lambda **kw: (RV.GRADER_DIVERGED, DIVERGED_2260, []))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo\n")
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "skill: foo (#610)", item_id=610)
    assert "diverged" in str(ei.value)
    rows = _rows("vault_review", 610)
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "diverged" and rows[0]["blocking"] is True
    assert rows[0]["clauses"] == []
    assert "generation diverged at 8192 tokens" in rows[0]["findings"]
    # The change is untouched: a grading that ran out of room says nothing about
    # the diff, so there is no defect to revert and the next attempt re-grades it.
    assert (vault / "skills" / "foo" / "SKILL.md").read_text().startswith("---\nname: foo")
    assert _rows("vault_land", 610) == [], "attempt 1 must not write a land row"


def test_a_spent_diverged_vault_review_refuses_the_land_with_a_row(vault, items, monkeypatch):
    """#2263 clause 4 on the divergence path. `retry` and `unsound` only go
    blocking on the SECOND review (#975), because those name a defect an author
    can fix; a divergence names a grading that does not exist and cannot be fixed
    by landing, so at attempt 2 it refuses — and writes the `ok: false` land row
    that #2260's ledger never got."""
    _write_six_clause_item(items)
    monkeypatch.setattr(V, "GRADER", lambda **kw: (RV.GRADER_DIVERGED, DIVERGED_2260, []))
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo\n")
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#610)", item_id=610)
    head_before = _vault_head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "skill: foo again (#610)", item_id=610)
    assert "reverted" in str(ei.value)
    lands = _rows("vault_land", 610)
    assert len(lands) == 1 and lands[0]["ok"] is False
    assert lands[0]["review"] == "diverged"
    assert lands[0]["landing_clauses"] == [] and lands[0]["review_clauses"] == []
    assert "generation diverged" in lands[0]["review_reason"]
    assert _rows("vault_review", 610)[-1]["attempt"] == 2
    # Nothing was committed and the edit is gone, which is #975's shape kept for a
    # failure no author can fix by landing.
    assert _vault_head(vault) == _head(vault) == head_before
    assert V._git("status", "--porcelain").stdout.strip() == ""


# ── #2341: a grading the grader could not finish may not spend an attempt ─────
#
# Item #2335 (two paragraphs in `skills/youtube-digest/SKILL.md`, a five-clause
# contract) was refused twice by `automod_vault_land` on 2026-10-07: `attempt: 1
# kind: incomplete` at 07:34:24Z and `attempt: 2 kind: diverged` at 07:35:58Z,
# every row `blocking: true`, `review_grader_failed: true`, `clauses: []`, and
# BOTH naming "clause(s) 1, 2, 3 (call 1 of 2)". The second reverted the file.
# Two graders that graded nothing had exhausted the item's review budget, because
# `_vault_review_attempts` sums exactly these rows against `VAULT_REVIEW_MAX = 2`.
# `review.grade_vault` now re-asks the failing indices at a smaller chunk INSIDE
# one call, so the attempt is only ever spent by a failure that shrinking could
# not get past. These three tests drive the real `land()` with the real
# `grade_vault` and replace only `run_grader`, the backend seam.

FIVE = [f"clause {i} of a five-clause vault contract" for i in range(1, 6)]
DIVERGED_AT_8192 = ("finalizer failed: generation diverged at 8192 tokens — every field "
                    "this schema admits is capped, so the object running past them is "
                    "malformed output, not a budget")


def _five_clause_asked(prompt: str) -> list[int]:
    """Which of the five clauses ONE grading prompt asks for, read off the prompt."""
    return [i for i, t in enumerate(FIVE, 1) if f"{i}. {t}" in prompt]


# `_scratch_vault` commits `skills/foo/SKILL.md` as exactly COMMITTED_SKILL, so a
# test that writes those bytes back has staged a NO-OP: `revert_paths` reports every
# tracked path it checks out, so "reverted" and an empty `git status` would hold even
# with nothing to undo, and "the edits are still in place" could not fail. The review
# rung caught exactly that on this round's first attempt, so the two failure tests
# below stage a real edit and assert the BYTES either side of the revert.
COMMITTED_SKILL = "---\nname: foo\n---\n# foo\n"
EDITED_SKILL = "---\nname: foo\n---\n# foo\n\n## The convention paragraph under review\n"


def _met_vault_answer(indices: list[int]) -> dict:
    """A `run_grader` result grading exactly those clauses `met`."""
    return {"ok": True, "structured": {
        "premise": "sound", "summary": "each clause read off disk", "test_honesty": [],
        "seams_unverified": [],
        "clauses": [{"clause": i, "verdict": "met", "evidence_path": "skills/foo/SKILL.md",
                     "evidence_line": 1, "test_node_id": "", "how_verified": "read",
                     "note": f"read line 1 for clause {i}"} for i in indices]}}


def test_a_review_that_only_comes_back_after_shrinking_spends_no_attempt(vault, items,
                                                                        monkeypatch):
    """#2341 clause 2, on #2335's own contract. The planned 3-clause chunk
    diverges; the same clauses answered one at a time come back fine. That is an
    ORDINARY review — `pass`, one verdict per clause, one non-blocking row — the
    land commits, and `_vault_review_attempts` does not move across the shrunk
    calls, which is the whole point: #2335 is unlandable because that count moved
    twice on a grader that never graded a single clause."""
    write_item(items, 630, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    asked = []

    def diverge_on_a_three_clause_chunk(**kw):
        slice_ = _five_clause_asked(kw["prompt"])
        asked.append(slice_)
        return ({"ok": False, "error": DIVERGED_AT_8192} if len(slice_) == 3
                else _met_vault_answer(slice_))
    monkeypatch.setattr(RV, "run_grader", diverge_on_a_three_clause_chunk)
    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo measured\n")
    before = V._vault_review_attempts(630)
    out = V.land(["skills/foo/SKILL.md"], "skill: foo names the measured convention (#630)",
                 item_id=630)
    assert out["review"] == "pass", out
    # 1-3 diverged and came back as three single-clause asks; 4-5 answered at its
    # planned size, so the shrink stops as soon as the grader can hold the question.
    assert asked == [[1, 2, 3], [1], [2], [3], [4, 5]], asked
    rows = _rows("vault_review", 630)
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "pass" and rows[0]["blocking"] is False, rows[0]
    assert not rows[0].get("review_grader_failed"), rows[0]
    assert [c["clause"] for c in rows[0]["clauses"]] == [1, 2, 3, 4, 5], rows[0]["clauses"]
    lands = _rows("vault_land", 630)
    assert len(lands) == 1 and lands[0]["ok"] is True, lands
    assert [c["clause"] for c in lands[0]["review_clauses"]] == [1, 2, 3, 4, 5], lands[0]
    assert V._vault_review_attempts(630) == before == 0, "the shrunk calls spent no attempt"


def test_a_divergence_that_survives_shrinking_still_spends_an_attempt(vault, items,
                                                                     monkeypatch):
    """#2341 clause 3: shrinking must not become a way to land verdict-less
    reviews for ever. This stub diverges at EVERY size, so the failure stands after
    the shrink to one clause per call, and the rail #2240/#2260 exists for still
    fires — attempt 1 records `diverged` with `blocking: true`, attempt 2 reverts
    and writes the `ok: false` land row with `landing_clauses: []`, never a clean
    `review: skipped` beside an empty clause list."""
    write_item(items, 631, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": False, "error": DIVERGED_AT_8192})
    (vault / "skills" / "foo" / "SKILL.md").write_text(EDITED_SKILL)
    # `.strip()` eats porcelain's leading status column, so the expected value has
    # no space before the M.
    assert V._git("status", "--porcelain").stdout.strip() == "M skills/foo/SKILL.md", \
        "the edit under review must be a real diff, or the revert asserts nothing"
    assert V._vault_review_attempts(631) == 0
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#631)", item_id=631)
    rows = _rows("vault_review", 631)
    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "diverged" and rows[0]["blocking"] is True, rows[0]
    assert rows[0]["review_grader_failed"] is True and rows[0]["clauses"] == [], rows[0]
    assert rows[0]["attempt"] == 1
    assert V._vault_review_attempts(631) == 1, "a failure past the shrink IS an attempt"
    assert _rows("vault_land", 631) == [], "attempt 1 must not write a land row"
    head_before = _vault_head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "skill: foo again (#631)", item_id=631)
    assert "reverted" in str(ei.value)
    assert V._vault_review_attempts(631) == 2
    lands = _rows("vault_land", 631)
    assert len(lands) == 1 and lands[0]["ok"] is False, lands
    assert lands[0]["review"] == "diverged"
    assert lands[0]["landing_clauses"] == [] and lands[0]["review_clauses"] == []
    assert _rows("vault_review", 631)[-1]["attempt"] == 2
    assert _vault_head(vault) == _head(vault) == head_before
    assert (vault / "skills" / "foo" / "SKILL.md").read_text() == COMMITTED_SKILL, \
        "the revert undid a real edit, which is what makes the assertions above mean it"
    assert V._git("status", "--porcelain").stdout.strip() == ""


def test_the_grader_failure_refusal_names_the_indices_and_the_size_reached(
        vault, items, monkeypatch):
    """#2341 clause 4's prose half, on the `incomplete` survivor. The non-final
    refusal used to end "land again, whose next attempt grades the contract in
    smaller pieces" while nothing about the chunking was attempt-dependent — so it
    told the author to do precisely the thing that reproduced the identical
    3-clause chunk (#2335's two refusals both name clauses 1, 2, 3). That sentence
    is gone, and what the refusal carries instead is the clause index left ungraded
    and the per-call size the grading reached, ahead of the long finalizer text that
    the 800-character cut would otherwise drop."""
    write_item(items, 632, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    asked = []

    def answers_no_clauses(**kw):
        asked.append(_five_clause_asked(kw["prompt"]))
        return _met_vault_answer([])
    monkeypatch.setattr(RV, "run_grader", answers_no_clauses)
    (vault / "skills" / "foo" / "SKILL.md").write_text(EDITED_SKILL)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "skill: foo (#632)", item_id=632)
    msg = str(ei.value)
    assert "smaller pieces" not in msg, msg
    assert "the edits are still in place — land again" in msg, msg
    assert "for clause(s) 1 (1 clause per call)" in msg, msg
    assert "asked at 3 clauses per call shrank to 1 clause per call" in msg, msg
    assert "[2 grading generations issued]" in msg, msg
    assert asked == [[1, 2, 3], [1]], asked
    rows = _rows("vault_review", 632)
    assert rows[0]["kind"] == "incomplete" and rows[0]["blocking"] is True, rows[0]
    assert (vault / "skills" / "foo" / "SKILL.md").read_text() == EDITED_SKILL, \
        "a first-attempt grader failure leaves the edit it refused to grade in place"
    assert V._git("status", "--porcelain").stdout.strip() == "M skills/foo/SKILL.md", \
        "and the working tree still carries the diff, which the no-op could not show"


def test_a_review_that_grades_only_some_clauses_cannot_be_landed_as_pass(
        vault, items, monkeypatch):
    """#2263 clause 4 on the shape #2325 landed with: a `pass` carrying five
    verdict rows for a six-clause contract. `landing_clauses` covers what `land()`
    grades from the commit itself, so the gap here is a plain ungraded clause —
    and with a prior refusal in the ledger (attempt 2) it is a refusal, not a
    `review: pass` carrying a silently short clause list.

    The attempt is seeded the way the #412 and #546 tests seed it, because
    `_vault_review_attempts` counts this item's rows since its implement turn
    started and the count is not what this test is about."""
    _write_six_clause_item(items, 611)
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "five of six", [{"clause": i, "verdict": "met"} for i in range(1, 6)]))
    S.append_event({"event": "vault_review", "item_id": 611, "kind": "retry",
                    "blocking": True, "attempt": 1, "findings": "seam unverified: x"})
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "one.md").write_text("# first edit\n")
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["memory/one.md"], "note (#611)", item_id=611)
    assert "no verdict for clause(s) 6 of 6" in str(ei.value), str(ei.value)
    lands = _rows("vault_land", 611)
    assert len(lands) == 1 and lands[0]["ok"] is False
    assert lands[0]["review"] == "pass", "the refusal is the short verdict, not the kind"
    assert "clause(s) 6" in lands[0]["review_reason"]
    # The refusal is recorded where a refusal belongs — on the LAND row — and the
    # review row beside it says which clause went ungraded, so a reader of either
    # row alone can tell this was a grading that stopped five clauses short.
    rows = _rows("vault_review", 611)
    assert [r["blocking"] for r in rows] == [True, False], rows
    assert rows[-1]["verdict_shortfall"].startswith("no verdict for clause"), rows[-1]
    assert _head(vault) == _vault_head(vault), "and the edits were reverted"
    # The same verdict is complete once the sixth clause is the landing's own, so
    # the gate measures the gap and not the row count.
    assert V._vault_verdict_shortfall(
        611, "pass", [{"clause": i, "verdict": "met"} for i in range(1, 6)], []) == \
        "no verdict for clause(s) 6 of 6"
    assert V._vault_verdict_shortfall(
        611, "pass", [{"clause": i, "verdict": "met"} for i in range(1, 6)], [6]) == ""


def test_a_landing_clause_closes_the_gap_a_short_verdict_leaves(vault, items, monkeypatch):
    """The refusal must not bite the shape #955 built: five clauses graded and the
    sixth IS the landing, which `land()` fills in from the commit. The verdict is
    complete by the time anyone reads the row, so there is nothing to refuse."""
    write_item(items, 612, SIX[:5] + [
        "The change is submitted through `automod_vault_land` as one call naming exactly "
        "the paths above, and no path under ~/lloyd changes."])
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "five graded, sixth is the landing",
        [{"clause": i, "verdict": "met"} for i in range(1, 6)]
        + [{"clause": 6, "verdict": "post_landing", "subject": "landing"}]))
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "first.md").write_text("# first edit\n")
    out = V.land(["memory/first.md"], "note (#612)", item_id=612)
    assert out["ok"] is True, out["errors"]
    assert out["landing_clauses"] == [{"clause": 6, "verdict": "met", "commit": out["commit"]}]
    assert _rows("vault_review", 612)[-1]["blocking"] is False
    # Now ON the refusal gate: a prior blocking review makes this attempt 2, where
    # the gap check runs. Five graded clauses plus the landing's own sixth is a
    # complete verdict, so the land goes through — the gap test must count
    # `landing_clauses`, or every #955 round in the pool gets refused.
    S.append_event({"event": "vault_review", "item_id": 612, "kind": "retry", "blocking": True})
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "thing.md").write_text("# second edit\n")
    out = V.land(["memory/thing.md"], "note retried (#612)", item_id=612)
    assert out["ok"] is True, out["errors"]
    # The gate that let it through, read directly: five graded clauses plus the
    # landing's own sixth leaves no gap, so there is nothing to refuse.
    assert V._vault_verdict_shortfall(
        612, "pass", [{"clause": i, "verdict": "met"} for i in range(1, 6)], [6]) == ""
    assert V._vault_verdict_shortfall(
        612, "pass", [{"clause": i, "verdict": "met"} for i in range(1, 6)], []) == \
        "no verdict for clause(s) 6 of 6"


def test_an_unbound_or_non_vault_surface_land_is_still_landed(vault, items, monkeypatch):
    """The two refusals the bound must NOT make. An unbound land has no contract to
    be ungraded against (every path in this file up to #955, and the whole
    consolidation sweeper). And a `mixed` item's vault half: `grade_vault` abstains
    on that surface by policy, so a verdict there never exists and the refusal
    would be permanent — `backlog.vault_review_outcome` reads vault verdicts for
    `vault` items only, and this is the same boundary."""
    monkeypatch.setattr(V, "GRADER", lambda **kw: (RV.GRADER_DIVERGED, DIVERGED_2260, []))
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "unbound.md").write_text("# unbound edit\n")
    out = V.land(["memory/unbound.md"], "unbound note edit")
    assert out["ok"] is True and out["review"] == "skipped", "no contract, no review"
    # Mixed surface, already ON its second attempt: `grade_vault` abstains there by
    # policy, so this is what the seam really receives for #551's shape — a
    # six-clause contract, no verdict rows, and no vault verdict it is ever going
    # to get. Refusing it would strand every mixed item's vault half.
    write_item(items, 613, SIX)
    _ev(event="backlog_triage", item_id=613, verdict="confirmed", surface="mixed",
        acceptance="x", acceptance_clauses=SIX)
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", MIXED_ABSTENTION, []))
    S.append_event({"event": "vault_review", "item_id": 613, "kind": "retry", "blocking": True})
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "mixed.md").write_text("# mixed half\n")
    out = V.land(["memory/mixed.md"], "mixed half, attempt 2 (#613)", item_id=613)
    assert out["ok"] is True, out["errors"]
    assert out["review"] == "skipped"
    assert _rows("vault_review", 613)[-1]["blocking"] is False
    assert _rows("vault_land", 613)[-1]["ok"] is True



# ======================================================================================
#  #2383 — a budget-short agreement skip names the failures it saw, and the probe's
#  budget is derived from measured draw cost instead of the bare 300.0.
#
#  The shape is on the ledger three times over 2026-10-06..10-07: `guards.state ==
#  "skipped"` with `guards.candidate.failed > 0` and `ok: true` — a vault commit that
#  went in over node ids the probe had already run and watched fail, with the ids
#  themselves nowhere on the row. All three carry the same reason, read off the rows:
#  `only 1 of the 2 draws against the vault as proposed could run inside the 300s probe
#  budget` — the parallel draw cost 292.6, 246.8 and 238.4 s of the 300, and two of the
#  second draws were re-asking 135 and 121 nodes when they ran out. The nodes they
#  re-asked are exactly the ids `unadjudicated` now carries.
#
#  Every pytest run here is stood in, and so is the clock. That is deliberate: the
#  clauses are about what the probe REPORTS about a budget, not about spending one, and a
#  test that waited 296 s to observe a skip would be a test that cannot run in the gate
#  whose tests lock the probe is holding. The real `_copy_vault`/`baseline_vault` are
#  left in place — `_side_of`, which decides which side a stood-in run was handed, reads
#  the two mirrors' bytes, so a stub of the copy would make both mirrors the same side
#  and score a one-sided A/B as a comparison.
# ======================================================================================

#: The two nodes the stood-in parallel run fails, in the order it reports them. The
#: pair is deliberately NOT in sorted order, and the pin below is what lets the test
#: claim first-seen order at all: a list that came out alphabetical is visibly a
#: different list from the one the runs reported.
SEEN_A = COUNT_NODE
SEEN_B = PINNED_NODE
assert SEEN_B < SEEN_A, "the first-seen-order claim needs the fixture pair unsorted"


class _QuietSlot:
    """A won tests-lock, whose `release` the probe's `finally` may call (#2743)."""

    def release(self) -> None:
        pass


def _budget_runs(monkeypatch, *, parallel: dict, re_ask: list[dict] | None = None,
                 base: list[dict] | None = None, real_clock: bool = False,
                 record: dict | None = None, queue_wait_s: float | None = None,
                 queue: dict | None = None):
    """Stand in every run the probe launches, each with the cost and verdict named.

    `parallel`, `re_ask[i]` and `base[i]` carry `seconds` (what it cost — the clock
    advances by exactly this, so "the second draw could not start" is arithmetic and not
    a fact about how long `git worktree add` took the day the suite ran), `failed` and an
    optional `ran`.

    Returns the list of re-ask calls the probe made. A test that needs to assert a draw
    NEVER STARTED has to be able to say so: `ran: 0` on the row cannot distinguish a draw
    that timed out mid-run from one that was never launched, which is the same
    ambiguity #2383 found on the row itself.

    `record`, when given, is filled with `{side: [timeout, ...]}` — the run allowance the
    probe handed each launch, in call order. A draw's scripted `seconds` is what it
    COST; only the handed timeout says what it was ALLOWED to spend, which is the whole
    content of #2521 (a fake that dropped that argument could not tell a bounded launch
    from a wholesale one, and the node would pass on the old code).

    `queue_wait_s` stands in the queue for the gate's tests lock too: the probe's wait
    becomes a fake that moves the same clock by exactly that many seconds and reports
    them back as `lock_wait_s`. #2743 needed that to be a number a test can name — the
    clause is "a wait of W must not shrink an allowance by W", and a fake that took the
    real lock would make W a fact about what else the box was running. The fake accepts
    either call signature, so the same helper shows the old code shrinking the runs and
    the new one not. `queue`, when given, is filled with `{asked: [...]}` — the ceiling
    the probe handed the wait, which the new call site passes nothing for.
    """
    re_ask = re_ask if re_ask is not None else []
    base = base if base is not None else [{"seconds": 3.0}]
    re_asked: list[list[str]] = []
    base_calls = {"n": 0}

    clock = (_OffsetClock() if real_clock else _SteppedClock())

    proposed_calls = {"n": 0}

    def fake(python, tree, files, vault, data_root, mark, budget, workers=1):
        side = _side_of(Path(vault))
        if record is not None:
            # The first proposed-side call is the parallel whole-tree draw; everything
            # else on that side is a serial re-ask, and the pre-land side is serial by
            # construction. Keyed separately so a node can bound a re-ask without
            # mistaking the parallel launch's allowance for one.
            which = ("parallel" if side == "proposed" and proposed_calls["n"] == 0
                     else "re-ask" if side == "proposed" else "pre-land")
            record.setdefault(which, []).append(float(budget))
        spec: dict = {}
        if side == "proposed":
            # The FIRST proposed-side call is the whole-tree parallel draw and every one
            # after it is a serial re-ask of the failures it reported — both carry a file
            # list, so the call order is the only thing that tells them apart.
            if proposed_calls["n"] == 0:
                spec = parallel
            else:
                re_asked.append(list(files))
                spec = re_ask[len(re_asked) - 1] if len(re_asked) <= len(re_ask) else {}
            proposed_calls["n"] += 1
        else:
            spec = base[min(base_calls["n"], len(base) - 1)]
            base_calls["n"] += 1
        seconds = float(spec.get("seconds", 5.0))
        clock.advance(seconds)
        # The two denominators `_run_selection` really reports, computed the way it
        # computes them (#5013 clause 4). `targets` is the argument count it was handed
        # and `files` the distinct files those arguments name, split through the
        # producer's own `_failing_files` rather than a copy of the rule: a fake that
        # said `files = len(files)` would report 2 files for the 2-node-over-1-file
        # re-ask this helper stands in for, and every node reading `targets` off it would
        # be reading the fake, not the code. An empty argument list keeps the old
        # default, so a node standing in a whole-selection draw is unchanged.
        args = list(files or [])
        named = len(VG._failing_files(args)) if args else int(spec.get("files", 196))
        targets = len(args) if args else int(spec.get("files", 196))
        return {"ran": int(spec.get("ran", 1)), "failed": list(spec.get("failed") or []),
                "note": spec.get("note", ""), "excerpt": spec.get("excerpt", ""),
                "seconds": seconds,
                "files": named, "targets": targets,
                "workers": int(spec.get("workers", workers))}

    def _slot(*args, **kw):
        # Either signature: the call site passed the unspent budget before #2743 and
        # passes nothing after it, and a fake keyed to one of the two would let the
        # node silently stop measuring the thing it names.
        asked = args[0] if args else kw.get("max_wait_s")
        if queue is not None:
            queue.setdefault("asked", []).append(
                None if asked is None else float(asked))
            queue.setdefault("waited", []).append(float(queue_wait_s))
        clock.advance(float(queue_wait_s))
        return _QuietSlot(), round(float(queue_wait_s), 1)

    monkeypatch.setattr(VG, "_run_selection", fake)
    monkeypatch.setattr(VG.time, "time", clock.time)
    if queue_wait_s is not None:
        monkeypatch.setattr(VG, "_wait_for_tests_slot", _slot)
    # `tests/conftest.py` sets the nesting env for the whole suite so ~25 `land()` calls
    # do not each spawn a ~70 s pytest child; a test of the probe has to clear it, which
    # is what the `probed` fixture does for the tests that go through `land()`.
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)
    return re_asked


def _budget_ledger(tmp_path, rows: list[dict], name: str = "budget-ledger.jsonl") -> Path:
    """A promotions ledger holding exactly `rows`, for `probe_budget` to read."""
    path = tmp_path / name
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _drawn_row(parallel_seconds: float, retry_seconds: float | None = None) -> dict:
    """A `vault_land` row of the shape this code writes, to derive a budget FROM.

    `guards.candidate.seconds` is the parallel draw's cost and `guards.parallel_retry`
    the re-ask's; both are the fields #2383 clause 5 puts on the row, so a row built by
    the code under test is the only honest input to the derivation.
    """
    guards: dict = {"state": "checked", "refuse": False, "seconds": parallel_seconds,
                    "candidate": {"ran": 1, "failed": 0, "seconds": parallel_seconds}}
    if retry_seconds is not None:
        guards["parallel_retry"] = {"ran": 1, "failed": 0, "seconds": retry_seconds}
    return {"event": "vault_land", "created_at": "2026-10-08T00:00:00Z",
            "ok": True, "guards": guards}


def test_a_budget_short_skip_names_the_failures_it_saw_and_never_adjudicated(
        tmp_path, monkeypatch, vault, guard_tree):
    """Clause 1, and the acceptance check's first half: the ids, not just the count.

    The parallel draw costs 296 s of the 300 s fallback budget, leaving 4 s — under the
    5 s `MIN_RUN_SECONDS` the probe will not launch a pytest for — so the re-ask never
    starts. Before #2383 the row said `candidate.failed: 2` and nothing else: the ids
    were in `cand["failed"]` and dropped on exactly this path, because
    `parallel_only_failures` is computed further down than every budget-short return. A
    count alone is also the same number a row that DID adjudicate its failures carries,
    so a reader of `promotions.jsonl` could not tell the two apart at all.
    """
    _disagreement_vault(vault)
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 296.0,
                                                   "failed": [SEEN_A, SEEN_B]})

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert re_asked == [], "the re-ask ran, so this is not the budget-short shape"
    assert "could not start inside the 300s probe budget" in rep["reason"], rep["reason"]
    assert rep["unadjudicated"] == [SEEN_A, SEEN_B], rep
    assert rep["unadjudicated_count"] == 2, rep
    # First-seen order is a claim only this fixture can make: the reported order is the
    # reverse of sorted order, so a sorted implementation could not produce this list.
    assert rep["unadjudicated"][0] > rep["unadjudicated"][1], rep


def test_the_ledger_row_of_a_budget_short_land_names_the_failures_it_skipped(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """Clause 1 across the seam the acceptance is actually read across: `promotions.jsonl`.

    Everything above this node is a probe report in memory. The owed check is a scan of
    the LEDGER for rows where `guards.state == "skipped"` and a failure was seen —
    3-in-25 of the rows after #2283 — and a report nobody persisted cannot be scanned.
    This is one whole landing: the real `land()`, the real projection, the real row on a
    real ledger, with only the pytest children stood in. The vault commits anyway —
    whether a timed-out probe should block a land is a standing ruling this round does
    not make (vault `8034f5e5`, and owed to the owed-check job) — so the row is the only
    thing that can say afterwards what that commit went over.

    The budget here is the fallback 300.0, which is what production will use until the
    first row carrying re-ask seconds exists: a 296 s parallel draw leaves 4 s, under the
    5 s `MIN_RUN_SECONDS`, so no re-ask is launched at all. That is the tighter sibling
    of the three live rows — each of those got ONE draw in (292.6 s, 246.8 s and 238.4 s
    of parallel draw leave 7-62 s, enough to start a draw but not to finish a second) —
    and the reason this node drives the ledger end to end is the `candidate.failed > 0`
    + `state=skipped` pair, which every branch of it now has to reach the row with.
    """
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 296.0,
                                                   "failed": [SEEN_A, SEEN_B]},
                            real_clock=True)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")

    out = V.land(["skills/foo/SKILL.md"], "#2383 a land over seen failures", item_id=None)

    assert re_asked == [], "the re-ask ran, so this is not the budget-short shape"
    row = _events("vault_land")[-1]
    g = row["guards"]
    assert out["ok"] is True and g["state"] == "skipped" and g["refuse"] is False, g
    # The two keys the count is read from, on the row a later scan reads.
    assert g["unadjudicated"] == [SEEN_A, SEEN_B], g
    assert g["unadjudicated_count"] == 2, g
    assert g["candidate"]["failed"] == 2, "the count the row already carried stays"
    assert g["budget"] == 300.0 and g["seconds"] < g["budget"], g
    # The 300.0 is the fallback, and the fallback is a claim about an INPUT — so the
    # input is asserted, not left to the fixture's `S.LEDGER_PATH` redirect: this row
    # lands in the same file the probe just read looking for a measured draw, and the
    # source string names it. Without that the pin would hold for a budget derived from
    # some ledger nobody chose.
    assert str(g["budget_source"]).startswith("fallback"), g
    assert str(S.LEDGER_PATH) in str(g["budget_source"]), g
    # Nothing was dismissed, because nothing was re-asked: a dismissal list beside these
    # ids would say the probe attributed them after all.
    assert "parallel_only_failures" not in g and "flake_only_failures" not in g, g["unadjudicated"]


def test_the_named_failures_span_every_draw_and_are_capped_beside_the_true_count(
        tmp_path, monkeypatch, vault, guard_tree):
    """Clause 1's union, cap and count, on the skip that DID get a draw running.

    One of the three live rows of this shape re-asked 135 nodes and finished one of its
    two draws, so the union has to span the parallel run AND the draw that reported — a
    node the serial re-ask also lost is still a failure this land is committing over,
    and the reason a second draw exists at all is that the first could not settle it.
    Twelve ids exercise the cap: 10 names on the row, 12 in the count, so a truncated
    list can never be read as the whole set.
    """
    _disagreement_vault(vault)
    ids = [f"tests/test_guard.py::test_seen_{i:02d}" for i in range(12)]
    # Draw one reports two ids the parallel run had not — one of them new — so the union
    # is demonstrably over draws and not a copy of the parallel list.
    re_asked = _budget_runs(monkeypatch,
                            parallel={"seconds": 245.0, "failed": ids[:11]},
                            re_ask=[{"seconds": 5.0, "failed": [ids[11], ids[0]]},
                                    {"seconds": 45.0, "ran": 0, "failed": [],
                                     "note": "canned: timed out after 45.0s"}])

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["state"] == "checked" and rep["proposed_runs"] == 1, rep
    # #5121 clause 2 moved this return's state from `skipped` to `checked`: one proposed
    # draw DID run and named its failures, and `skipped` on this ledger reads as an
    # abstention. The naming rules this node is about are untouched.
    assert len(re_asked) == 2, re_asked
    assert rep["unadjudicated_count"] == 12, rep
    assert rep["unadjudicated"] == ids[:10], rep["unadjudicated"]
    assert len(rep["unadjudicated"]) == 10, "the cap is 10 names"
    assert rep["unadjudicated"][10 - 1] == ids[9], "first-seen order, truncated, not sorted"


def test_the_first_serial_re_ask_is_bounded_so_the_second_proposed_draw_still_launches(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2521 clause 1: the first re-ask gets a SHARE, not the whole remainder.

    The harm on the ledger is one draw eating the probe: 2026-10-07T03:54:53Z drove a
    serial re-ask over 135 nodes until the row's own arithmetic read `-0.0s left`, it
    answered `ran: 0`, and the loop stopped there — the second proposed-side draw never
    started, and the land committed over 2 seen failures with
    "the serial re-ask ... answered nothing". Every serial draw was handed
    `run_budget()`, the entire unspent budget, so the draw that could not finish was
    also the draw that left nothing for the one still owed.

    The budget here is the derived 400.0 s (a 200.0 s parallel draw + 4 x 50.0 s of
    measured serial draw cost off the fixture ledger), the parallel draw costs 200.0 s of
    it, and the first re-ask is scripted as a draw that spends ALL of a 100 s allowance
    and reports nothing — the exact shape of that row. What the clause asks is that the
    allowance handed to it be less than the 200.0 s on hand, and that the second draw
    still be launched afterwards, which is what the handed-timeout record says.
    """
    _disagreement_vault(vault)
    record: dict = {}
    re_asked = _budget_runs(
        monkeypatch, parallel={"seconds": 200.0, "failed": [SEEN_A]},
        re_ask=[{"seconds": 100.0, "ran": 0, "failed": [],
                 "note": "canned: timed out after 100.0s"},
                {"seconds": 60.0, "failed": [SEEN_A]}],
        record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=_budget_ledger(tmp_path, [_drawn_row(200.0, 50.0)],
                                                   name="measured-400.jsonl"))

    assert rep["budget"] == 400.0, rep["budget"]
    handed = record["re-ask"]
    # Half of the 200.0 s that was unspent when the launch was made, and so strictly
    # below it: on the old code this is 200.0 (the whole remainder) and the assert fails.
    assert handed[0] == 100.0, handed
    assert handed[0] < 200.0, handed
    # The draw still owed keeps its own room: 400 - 200 - 100 = 100.0 s, launchable.
    assert len(re_asked) == 2, f"the second draw never launched: {re_asked}"
    assert handed[1] == 100.0 and handed[1] >= VG.MIN_RUN_SECONDS, handed
    # One draw reported and one did not, so the failure still cannot be attributed —
    # bounded launches buy a roomlier skip, never a verdict the draws did not reach.
    # #5121 clause 2 renamed that state: the draw that ran is `checked`, not `skipped`, and
    # `refuse is False` is the half of this line that #2521 was actually about.
    assert rep["state"] == "checked" and rep["refuse"] is False, rep["reason"]
    assert rep["proposed_runs"] == 1, rep
    assert "only 1 of the 2 draws against the vault as proposed could run" \
        in rep["reason"], rep["reason"]
    assert "400s probe budget" in rep["reason"], rep["reason"]
    assert rep["unadjudicated"] == [SEEN_A], rep


def test_the_first_pre_land_draw_is_bounded_so_the_second_baseline_draw_still_launches(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2521 clause 2: the A/B's second side is reserved for too, not just the re-ask.

    Same probe, the other half of the comparison: both proposed draws lose the node
    (200.0 + 60.0 + 60.0 s of the derived 400.0 s, leaving 80.0 s), so the pre-land side
    is reached with 2 draws owed and 80.0 s in hand. Handed the whole remainder, the
    first baseline draw that runs long ends the A/B on one side and the row answers
    "only 1 of the 2 draws against the pre-land vault could run" — the same non-answer
    clause 1 removes, on the side that decides whether a red node is this land's.
    """
    _disagreement_vault(vault)
    record: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 200.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 60.0, "failed": [SEEN_A]},
                         {"seconds": 60.0, "failed": [SEEN_A]}],
                 base=[{"seconds": 40.0, "failed": [SEEN_A]},
                       {"seconds": 40.0, "failed": [SEEN_A]}],
                 record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=_budget_ledger(tmp_path, [_drawn_row(200.0, 50.0)],
                                                   name="measured-400.jsonl"))

    handed = record["pre-land"]
    assert handed[0] == 40.0, handed          # (400 - 320) / 2 draws still owed
    assert handed[0] < 80.0, handed           # strictly below the whole remainder
    assert len(handed) == 2, f"the second baseline draw never launched: {handed}"
    assert handed[1] == 40.0, handed          # all that is left is its own, once owed=1
    # The node lost both pre-land draws too, so it is the box and not this land.
    assert rep["state"] == "checked" and rep["refuse"] is False, rep["reason"]
    assert rep["baseline_runs"] == 2, rep
    assert rep["pre_existing"] == [SEEN_A], rep


def test_a_reserve_that_cannot_be_met_launches_no_re_ask_and_stays_an_unattributed_skip(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2521 clause 3: an unmet reserve is a skip BEFORE launching, never a refusal.

    The 300.0 s fallback budget, a 294.0 s parallel draw, 6.0 s left. Six seconds is
    above the 5.0 s `MIN_RUN_SECONDS` the old gate checked, so the old code launched a
    re-ask it knew could not finish — and the row said the re-ask "answered nothing"
    when what happened was that 3.0 s could not report. Sharing 6.0 s between the 2 draws
    still owed gives 3.0 s each, under the floor, so nothing is launched at all.

    And the land still goes: `refuse` stays False, which is #2036's standing rule that a
    probe outage is never a refusal, and the `reason` still names both the probe budget
    and the seconds left so the skip is not a mystery to whoever reads the row. That
    pair across the ledger seam is pinned end to end by
    `test_the_ledger_row_of_a_budget_short_land_names_the_failures_it_skipped`.
    """
    _disagreement_vault(vault)
    record: dict = {}
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 294.0,
                                                   "failed": [SEEN_A, SEEN_B]},
                            record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["budget"] == 300.0 and rep["budget_source"].startswith("fallback"), rep
    assert re_asked == [], f"a run was launched on 3.0s of share: {re_asked}"
    assert record.get("re-ask", []) == [], record
    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert "could not start inside the 300s probe budget" in rep["reason"], rep["reason"]
    # Budget and seconds left, named, as the clause requires.
    assert "6.0s left" in rep["reason"], rep["reason"]
    assert "2 draws still owed" in rep["reason"], rep["reason"]
    # The reserve is what stopped the launch, not an empty budget: 6.0 s is more than one
    # draw needs, and less than two draws each need. That band is this clause.
    assert VG.MIN_RUN_SECONDS <= 6.0 < 2 * VG.MIN_RUN_SECONDS, VG.MIN_RUN_SECONDS
    assert rep["unadjudicated"] == [SEEN_A, SEEN_B], rep
    assert "baseline" not in rep, rep
    # The denominator the skip is read on: zero draws completed because zero were
    # launched, which is the "found nothing" distinction the row exists to carry.
    assert rep["proposed_runs"] == 0, rep


def test_a_reserve_that_cannot_be_met_launches_no_pre_land_draw_and_never_refuses(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2521 clause 3 on the pre-land side: 9.0 s left buys no first draw either.

    The proposed side completed both draws and confirmed the node (200.0 + 95.0 + 96.0 s
    of 400.0 s, leaving 9.0 s), so this is the branch that has already done the work and
    is about to ask the pre-land side. The old check was `run_budget() < MIN_RUN_SECONDS`
    — 9.0 s passes it — and the first baseline draw then took all 9.0 s, timed out, and
    the row answered that the pre-land draw "answered nothing". Sharing 9.0 s between the
    2 draws owed here gives 4.5 s, under the floor, so the probe says up front that the
    pre-land run could not start, and still does not refuse.
    """
    _disagreement_vault(vault)
    record: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 200.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 95.0, "failed": [SEEN_A]},
                         {"seconds": 96.0, "failed": [SEEN_A]}],
                 record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=_budget_ledger(tmp_path, [_drawn_row(200.0, 50.0)],
                                                   name="measured-400.jsonl"))

    assert rep["proposed_runs"] == 2, rep  # the proposed side DID finish its work
    assert record.get("pre-land", []) == [], record
    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert "the pre-land run could not start inside the 400s probe budget" \
        in rep["reason"], rep["reason"]
    assert "9.0s left" in rep["reason"], rep["reason"]
    assert VG.MIN_RUN_SECONDS <= 9.0 < 2 * VG.MIN_RUN_SECONDS, VG.MIN_RUN_SECONDS
    assert "baseline" not in rep, rep
    assert "unadjudicated" not in rep, (
        "the proposed side attributed its failures, so naming them again here would "
        "say the opposite of what happened")


def test_a_queued_probe_still_hands_the_candidate_its_full_working_budget(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2743 clause 1: a second spent queued is not a second taken off the run.

    One deadline was fixed at `started + budget` and every run was handed what `left()`
    still said, so the queue for the gate's tests lock was spent out of the runs. The 40
    queued rows of `backlog/data/2026-10-15.2743-lloyd-automod-promotions.jsonl` each
    show it; the plain instance is #2729 at 2026-10-15T02:27Z — `lock_wait_s` 352.0
    against a `budget` of 503.9, the child launched with 150 s to finish a selection
    whose measured cost is ~311 s, and the row ends `candidate.ran: 0` after 150.6 s.
    Every one of the 25 rows that queued past half its budget ended `ran: 0`; the 8 rows
    that ever got a candidate run out queued 12 to 122 s.

    The clause is arithmetic about the allowance handed to the launch, so that is what is
    pinned: a queue of exactly 200.0 s, the 300.0 s fallback budget, and the timeout the
    candidate was given recorded AT the launch. On the old code that figure is 100.0 —
    the budget minus the wait — and the assert below fails. On the new one it is the
    whole 300.0 s working budget, while `lock_wait_s` still reports the 200.0 s the queue
    took and `seconds` still counts it: the change moves where the wait is charged, it
    never hides it.

    The handed figure is also the number the child says out loud: `_run_selection`
    renders `(the {budget:.0f}s it was given)` into its timeout note from this very
    parameter, which is how #2729's row came to report a child given 150 s. The last
    assert pins that the note is still built from the allowance rather than from a number
    re-derived downstream, because a note that moved away from it would leave this node
    pinning a figure no row carries.
    """
    import inspect

    _disagreement_vault(vault)
    real_run = VG._run_selection       # before `_budget_runs` stands in for it
    record: dict = {}
    queue: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 1.0},
                 queue_wait_s=200.0, queue=queue, record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["budget"] == 300.0 and str(rep["budget_source"]).startswith("fallback"), rep
    assert rep["lock_wait_s"] == 200.0, rep       # the queue's cost stays on the report
    assert rep["seconds"] == 201.0, rep           # and inside the probe's wall clock
    assert record["parallel"] == [300.0], (
        f"a 200.0 s queue left the candidate {record['parallel'][0]}s of the 300.0 s "
        f"budget: the wait was charged against the run, which is the #2729 shape")
    assert queue["asked"] == [None], (
        f"the call site handed the queue {queue['asked']} again — the unspent run budget "
        f"is not the queue's bound")
    assert "{budget:.0f}s it was" in inspect.getsource(real_run), (
        "`_run_selection` no longer renders its own allowance into the timeout note, so "
        "the figure pinned above is not the number a row reports")

    assert rep["state"] == "checked" and rep["refuse"] is False, rep["reason"]


def test_the_tests_lock_queue_is_bounded_by_its_own_named_ceiling(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """#2743 clause 2: the queue's bound is a named constant, not the run budget.

    `PROBE_QUEUE_MAX_WAIT_S = 300.0` is sized off the witness extract, not picked: of the
    40 queued rows, the 8 that ever reached a candidate run had waited 12 / 18 / 24 / 48
    / 100 / 106 / 122 / 122 s, and the 32 that reached nothing had waited 66 to 476 s.
    300.0 s therefore sits above every historical wait that bought a verdict, so real
    contention still gets a slot with its full working budget, while the 476.2 s blind
    wait of 2026-10-13T18:49Z — which launched a child "given 0s" — cannot recur.

    The bound applied to the wait is `probe_queue_ceiling()`, read through `_tests_lock`
    rather than restated, and it is pinned where it can actually be observed: the number
    `acquire_wait` is asked to hold out for. Since #4408 that figure is
    `min(max(PROBE_QUEUE_MAX_WAIT_S, H), Gate.SERIAL_MAX_WAIT)`, H being the longest hold a
    probe has measured on its own rows — so the 300.0 s below is the FLOOR, and this node is
    the arm where the ledger tail holds no measurement (H = 0) and the bound is still exactly
    min(300.0, 2400.0). A shorter ask is honored, a longer one is not, and with the floor
    raised past `SERIAL_MAX_WAIT` it is the gate's 2400.0 s that binds — because a land that
    out-queues a gate rung is a synchronous request left hanging longer than any rung
    that gates the code half. The arm where a measured hold LIFTS the queue off 300.0 s is
    `test_the_tests_lock_queue_is_ceilied_by_the_longest_measured_hold`.

    And a lock still busy at the bound is the skip it already was, verbatim: `refuse`
    false, `ok` true across the ledger seam (#2036's standing rule that a probe outage
    never blocks a land and is never a pass either), and no `candidate` block, because no
    run was ever launched.
    """
    import inspect

    import scripts.automod.state as ST
    from scripts.automod.gate import Gate

    assert VG.PROBE_QUEUE_MAX_WAIT_S == 300.0, VG.PROBE_QUEUE_MAX_WAIT_S
    assert VG.PROBE_QUEUE_MAX_WAIT_S <= Gate.SERIAL_MAX_WAIT, Gate.SERIAL_MAX_WAIT
    # Its floor, stated because the number is re-derived by nothing: a queue shorter than
    # the budget every probe falls back to cannot be filled by the slowest successful draw
    # ever rowed (122.0 s) plus the working 300.0 s that draw needs. `PROBE_TIMEOUT_SECONDS`
    # is the module's own name for that floor, so the claim is pinned to a symbol and not
    # to a literal that could move out from under it.
    assert VG.PROBE_QUEUE_MAX_WAIT_S >= VG.PROBE_TIMEOUT_SECONDS == 300.0, (
        VG.PROBE_QUEUE_MAX_WAIT_S, VG.PROBE_TIMEOUT_SECONDS)
    # Declared BESIDE the budget ceiling: the two constants bound the two halves of one
    # probe — the runs and the queue — and whoever raises one has to be able to see the
    # other. The `#:` comment block above it does not count as adjacency; the assignment
    # line is what is measured.
    src = inspect.getsource(VG).splitlines()
    budget_at = next(i for i, ln in enumerate(src)
                     if ln.startswith("PROBE_BUDGET_CEILING_S"))
    queue_at = next(i for i, ln in enumerate(src)
                    if ln.startswith("PROBE_QUEUE_MAX_WAIT_S"))
    assert 0 < queue_at - budget_at <= 40, (
        f"queue ceiling declared at line {queue_at}, budget ceiling at {budget_at} — the "
        f"two bounds of one probe do not belong 40 lines apart")
    sig = inspect.signature(VG._wait_for_tests_slot)
    assert "remaining" not in sig.parameters, (
        "the wait takes the unspent run budget again, which is the charge this item "
        "exists to remove")

    applied: list[float] = []
    real_lock = ST.Lock

    class _RecordingLock:
        def __init__(self, path, owner=""):
            self.path, self.owner = path, owner

        def acquire_wait(self, max_wait, poll=None):
            applied.append(float(max_wait))
            raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

        def release(self) -> None:
            pass

    monkeypatch.setattr(ST, "Lock", _RecordingLock)
    pytest.raises(ST.LockHeld, lambda: VG._wait_for_tests_slot())
    assert applied == [300.0], f"the queue was held to {applied}, not 300.0"
    applied.clear()
    # A caller may ask for a SHORTER queue and gets it; asking for a longer one is not a
    # way past the ceiling, which is the whole point of the constant being a ceiling.
    pytest.raises(ST.LockHeld, lambda: VG._wait_for_tests_slot(12.0))
    assert applied == [12.0], applied
    applied.clear()
    pytest.raises(ST.LockHeld,
                  lambda: VG._wait_for_tests_slot(5 * Gate.SERIAL_MAX_WAIT))
    assert applied == [VG.PROBE_QUEUE_MAX_WAIT_S], applied
    applied.clear()
    # The bound is the MIN of the two constants, so raising the ceiling cannot put a
    # probe in front of a gate rung: with the ceiling past `SERIAL_MAX_WAIT`, it is the
    # rung's own 2400.0 s that holds the wait.
    monkeypatch.setattr(VG, "PROBE_QUEUE_MAX_WAIT_S", 5 * Gate.SERIAL_MAX_WAIT)
    pytest.raises(ST.LockHeld, lambda: VG._wait_for_tests_slot())
    assert applied == [Gate.SERIAL_MAX_WAIT], applied
    monkeypatch.setattr(VG, "PROBE_QUEUE_MAX_WAIT_S", 300.0)
    monkeypatch.setattr(ST, "Lock", real_lock)     # `land` needs its own real lock

    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)

    def _busy(*args, **kw):
        raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

    monkeypatch.setattr(VG, "_wait_for_tests_slot", _busy)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n\n#2743 the queue gave up.\n")
    out = V.land(["skills/foo/SKILL.md"], "#2743 the queue gave up", item_id=None)

    assert out["ok"] is True, out
    g = _events("vault_land")[-1]["guards"]
    assert g["state"] == "skipped" and g["refuse"] is False, g
    assert g["reason"] == ("the gate's tests lock stayed busy for the whole queue: "
                           "canned: tests lock held by gate-SM_TEST"), g
    assert "candidate" not in g and "unadjudicated" not in g, g
    assert g["budget"] == 300.0, g


def test_a_probe_that_queued_still_launches_every_serial_draw_its_reserve_permits(
        tmp_path, monkeypatch, vault, guard_tree):
    """#2743 clause 3: `_draw_allowance` is a share of the WORKING budget, not of what
    the queue left behind.

    The same 300.0 s fallback budget, the same queue of 200.0 s, and a node that loses
    every draw: the four serial draws get 149.5 / 298.0 s against the proposed vault and
    148.5 / 296.0 s against the pre-land one, which is what `_draw_allowance` gives the
    same shapes with no queue in front of them at all. On the old code the identical
    probe hands out 49.5 / 98.0 and 48.5 / 96.0 — every share measured against a budget
    the queue had already eaten — and the wider the wait, the more certain each draw was
    of timing out. The #2521 reserve is untouched by this: it is the same rule, now
    pointed at the budget it was always about.

    The second half is that the reserve skip still FIRES, and fires only on a working
    budget that is genuinely short: the same 200.0 s queue in front of a 294.0 s parallel
    draw leaves 6.0 s of the working 300.0, and shared between the 2 draws still owed that
    is 3.0 s each, under the 5.0 s a draw needs to be worth starting — so nothing launches
    and the reason still reads `6.0s left`. That is the figure the same shape produces with
    no queue in front of it, unchanged by the 200 s the queue took, where the old code's
    reason read `-194.0s left` — which is the difference between a reserve that measures
    the runs and one that measures the wait.
    """
    _disagreement_vault(vault)
    record: dict = {}
    re_asked = _budget_runs(
        monkeypatch, parallel={"seconds": 1.0, "failed": [SEEN_A]},
        re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                {"seconds": 1.0, "failed": [SEEN_A]}],
        base=[{"seconds": 1.0, "failed": [SEEN_A]},
              {"seconds": 1.0, "failed": [SEEN_A]}],
        queue_wait_s=200.0, record=record)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["lock_wait_s"] == 200.0 and rep["budget"] == 300.0, rep
    assert len(re_asked) == 2, f"a re-ask draw never launched: {re_asked}"
    assert record["re-ask"] == [149.5, 298.0], record
    assert record["pre-land"] == [148.5, 296.0], record
    assert rep["proposed_runs"] == 2 and rep["baseline_runs"] == 2, rep
    # The node lost all four draws, so it is the box and not this land — a verdict, not
    # the `answered nothing` non-answer the shrunken shares used to end in.
    assert rep["state"] == "checked" and rep["refuse"] is False, rep["reason"]
    assert rep["pre_existing"] == [SEEN_A], rep

    # The reserve half: 294.0 s of the 300.0 s working budget spent by the parallel draw
    # leaves 6.0 s, and 6.0 / 2 draws is under `MIN_RUN_SECONDS`, so nothing starts.
    re_asked2 = _budget_runs(monkeypatch, parallel={"seconds": 294.0,
                                                    "failed": [SEEN_A, SEEN_B]},
                             queue_wait_s=200.0, record={})
    rep2 = _probe_here(tmp_path, guard_tree, vault,
                       budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert re_asked2 == [], f"a draw started on a 3.0s share: {re_asked2}"
    assert rep2["lock_wait_s"] == 200.0, rep2       # the queue is charged, and only that
    assert rep2["proposed_runs"] == 0, rep2
    assert rep2["state"] == "skipped" and rep2["refuse"] is False, rep2["reason"]
    assert "could not start inside the 300s probe budget" in rep2["reason"], rep2["reason"]
    assert "6.0s left" in rep2["reason"], (
        f"the skip names what the queue left, not what the runs left: {rep2['reason']}")
    assert rep2["unadjudicated"] == [SEEN_A, SEEN_B], rep2


def test_a_probe_that_queued_reports_a_wall_clock_inside_the_stated_bound(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """#2743 clause 4: unbundling the queue leaves a STATED total, not an open one.

    `land()` is called synchronously by `agent_mcp/automod.py:957` with no outer timeout
    of its own, so moving the queue off the runs raises the worst-case call from one
    budget to a budget plus a queue: the bound is therefore part of the change, and these
    three legs pin it at the three levels it means something.

    (a) A probe that waits the whole 300.0 s ceiling and then runs cleanly reports 301.0 s
    against a bound of 300.0 budget + 300.0 ceiling + the 1.0 s `GROUP_TERM_GRACE_S` and
    3.0 s `REAP_DRAIN_S` the module already bounds a killed run with.

    (b) A queue can come back LATE: `state.Lock.acquire_wait` polls every 2.0 s, so the
    wait it reports can overshoot its ceiling by up to one interval. A 302.0 s wait is
    that case, and the 4.0 s of reap terms inside the bound is what absorbs it — the
    candidate is still handed the whole 300.0 s, where the old code had `left()` at -2.0
    and skipped the probe for want of a run. Past the reap terms the clamp is what holds
    the line: a 310.0 s wait leaves 294.0 s of the 604.0 s bound, so that is the
    allowance, and without the clamp the probe could reach 610 s against a stated 604.0.
    310.0 s is beyond what today's 2.0 s poll can produce, and it is tested anyway
    because the ceiling and the poll interval are two constants owned by two modules.

    (c) Across the ledger seam, on a row: `guards.seconds` <= `guards.budget` +
    `PROBE_QUEUE_MAX_WAIT_S` + the two reap terms, which is the shape the owed-check job
    reads.
    """
    bound = VG.PROBE_QUEUE_MAX_WAIT_S + VG.GROUP_TERM_GRACE_S + VG.REAP_DRAIN_S
    # The figure the clause states and the figure the module states are the same number;
    # if `probe_wall_bound` ever adds a term of its own, the asserts below would go on
    # proving a bound nobody wrote down.
    assert VG.probe_wall_bound(300.0) == 300.0 + bound, VG.probe_wall_bound(300.0)

    # (a) a full-ceiling wait, and a probe that still reaches a verdict.
    _disagreement_vault(vault)
    record: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 1.0},
                 queue_wait_s=VG.PROBE_QUEUE_MAX_WAIT_S, record=record)
    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")
    assert rep["lock_wait_s"] == 300.0 and rep["seconds"] == 301.0, rep
    assert rep["seconds"] <= rep["budget"] + bound, rep
    assert record["parallel"] == [300.0], record

    # (b) the wait comes back one poll interval past its ceiling — the overshoot the real
    # 2.0 s poll produces — and the reap terms inside the bound absorb it, so the run is
    # not what pays for the lock's lateness.
    record2: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 1.0},
                 queue_wait_s=VG.PROBE_QUEUE_MAX_WAIT_S + 2.0, record=record2)
    rep2 = _probe_here(tmp_path, guard_tree, vault,
                       budget_ledger=tmp_path / "no-ledger-here.jsonl")
    assert rep2["lock_wait_s"] == 302.0, rep2
    assert record2["parallel"] == [300.0], (
        f"a 302.0 s wait left the candidate {record2['parallel'][0]}s: the overshoot ate "
        f"the working budget again, which is the #2729 shape by 2 s instead of 352")
    assert rep2["seconds"] <= rep2["budget"] + bound, rep2
    assert rep2["state"] == "checked", rep2["reason"]

    # ...and an overshoot past those reap terms is where the clamp holds the line: 310.0 s
    # of the 604.0 s total is gone, so 294.0 s is what the run may have. Handed the whole
    # 300.0 s instead, a run that used it would put the probe at 610.0 s against the bound
    # asserted two lines up. 310.0 s is more than today's 2.0 s poll can produce; it is
    # tested because the ceiling and the poll interval are constants in two modules.
    record3: dict = {}
    _budget_runs(monkeypatch, parallel={"seconds": 1.0},
                 queue_wait_s=VG.PROBE_QUEUE_MAX_WAIT_S + 10.0, record=record3)
    rep3 = _probe_here(tmp_path, guard_tree, vault,
                       budget_ledger=tmp_path / "no-ledger-here.jsonl")
    assert record3["parallel"] == [294.0], (
        f"a 310.0 s wait handed the run {record3['parallel'][0]}s, so the probe's total is "
        f"bounded by nothing but the run's own appetite")
    assert rep3["lock_wait_s"] == 310.0 and rep3["seconds"] == 311.0, rep3
    assert rep3["seconds"] <= rep3["budget"] + bound, rep3

    # (c) the same bound on the row a later scan reads.
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _budget_runs(monkeypatch, parallel={"seconds": 1.0}, real_clock=True,
                 queue_wait_s=200.0)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n\n#2743 the bound is on the row.\n")

    out = V.land(["skills/foo/SKILL.md"], "#2743 a queued probe's wall clock",
                 item_id=None)

    assert out["ok"] is True, out
    g = _events("vault_land")[-1]["guards"]
    assert g["lock_wait_s"] == 200.0 and g["budget"] == 300.0, g
    assert g["candidate"]["ran"] == 1, g
    assert g["seconds"] <= g["budget"] + bound, (
        f"a probe that queued {g['lock_wait_s']}s spent {g['seconds']}s of the stated "
        f"{g['budget'] + bound:.1f}s ceiling")


def test_the_row_of_every_2383_key_is_what_the_ledger_keeps():
    """Clauses 1 and 5 on the ledger surface: `_guards_row`, the one writer of the row.

    The acceptance is phrased as a later read of `promotions.jsonl`, and `_guards_row` is
    the function that decides which of a report's fields survive into that file: it already
    reduced `candidate.failed` to a bare count, so an `unadjudicated` list it never
    projected would be invisible to exactly the reader this was written for. Called
    directly on reports built to the shapes the probe returns, because the projection is
    the boundary in question and a subprocess land would add nothing it is not pinned on.
    """
    ids = [f"tests/test_guard.py::test_seen_{i:02d}" for i in range(12)]

    # A budget-short proposed-side skip: 12 failures seen, the row keeps 10 names + the
    # count 12, so a truncated list can never be read as the whole set.
    skip = {"state": "skipped", "refuse": False, "seconds": 296.4, "budget": 300.0,
            "budget_source": "fallback `PROBE_TIMEOUT_SECONDS` (300s): no measured "
                             "serial re-ask draw cost",
            "reason": "the serial re-ask could not start inside the budget",
            "candidate": {"ran": 1, "failed": ids, "seconds": 296.4, "files": 196,
                          "workers": 8},
            "unadjudicated": ids[:10], "unadjudicated_count": 12,
            # Named on every report `agreement` writes, this branch included (#5013
            # clause 2), so the fixture is shaped as a real one.
            "budget_origin": "fallback"}
    row = V._guards_row(skip)
    assert row["unadjudicated"] == ids[:10], row
    assert row["unadjudicated_count"] == 12, row
    assert row["budget"] == 300.0 and row["seconds"] == 296.4, row
    assert row["budget_source"].startswith("fallback"), row
    assert row["budget_origin"] == "fallback", row
    assert "budget_clamped" not in row, (
        "the standing default was never cut down by the ceiling; the marker means the "
        "derivation asked for more than the ceiling would grant")
    assert row["candidate"]["failed"] == 12, "the count the row already carried stays"

    # A `checked` row whose draws attributed everything: no ids to claim, and every
    # draw's own cost present — the seconds no row carried before #2383, without which a
    # `parallel_retry: {ran: 0}` could not be told from a draw that timed out mid-run.
    checked = {"state": "checked", "refuse": False, "seconds": 264.0, "budget": 370.0,
               "budget_source": "measured from /ledger: parallel draw 290.0s",
               "budget_origin": "derived",
               "reason": "green against the vault as proposed",
               "candidate": {"ran": 7070, "failed": [ids[0]], "seconds": 245.0,
                             "files": 196, "workers": 8},
               "parallel_retry": {"ran": 3, "failed": [], "seconds": 7.5, "files": 1,
                                  "workers": 1},
               "parallel_retry_2": {"ran": 3, "failed": [], "seconds": 6.25, "files": 1,
                                    "workers": 1},
               "baseline": {"ran": 3, "failed": [], "seconds": 3.5},
               "baseline_2": {"ran": 3, "failed": [], "seconds": 2.25}}
    row = V._guards_row(checked)
    assert "unadjudicated" not in row and "unadjudicated_count" not in row, row
    assert row["budget"] == 370.0, row
    # #5013 clause 2 rewrote this node. It used to assert `budget_source` ABSENT on a
    # derived budget and argue that the absence was the signal ("its absence is what says
    # this budget was measured"). The distinction was right and the mechanism was not: a
    # missing key is read as a gap for every other reason a key goes missing, so the row
    # could not actually say what it meant. The origin now names the branch in one word on
    # EVERY branch, which is the same statement and is machine readable; what stays absent
    # is the derivation prose — ledger path, per-draw figures, arithmetic — which is
    # detail the row does not need.
    assert row["budget_origin"] == "derived", (
        "a `budget` of exactly 300.0 has to be able to say it is the standing default "
        "rather than a measurement that happened to land on 300.0 — and that works only "
        "if the derived branch is named too, which is the half the fallback-only copy "
        "left out")
    assert "budget_source" not in row, (
        "the origin is on the row; the derivation prose is not")
    assert "budget_clamped" not in row, (
        f"370.0 s derived against a {VG.PROBE_BUDGET_CEILING_S} s ceiling: nothing was "
        "capped")
    for key, secs in (("parallel_retry", 7.5), ("parallel_retry_2", 6.25),
                      ("baseline", 3.5), ("baseline_2", 2.25)):
        assert row[key]["seconds"] == secs, (key, row[key])

    # A skip that never reached a completed run: no candidate, no ids — clause 2's
    # absence preserved through the projection and not only in the report.
    never = {"state": "skipped", "refuse": False, "seconds": 6.0, "budget": 6.0,
             "budget_source": "caller-supplied `timeout=`",
             "reason": "the gate's tests lock stayed busy for the whole queue: held"}
    row = V._guards_row(never)
    assert "candidate" not in row and "unadjudicated" not in row, row
    assert row["budget"] == 6.0, row


def test_a_skip_that_reached_no_completed_run_keeps_candidate_and_reason_untouched(
        tmp_path, monkeypatch, vault, guard_tree):
    """Clause 2, on all three ways the probe reaches no completed run.

    The distinction the clause protects is "the probe watched failures and ran out of
    room" versus "the probe never got a run back". Naming an `unadjudicated` set for the
    second family would tell a reader there were failures to attribute where the parallel
    run itself answered nothing, so these rows keep their absent `candidate`, their
    absent `unadjudicated`, and their wording exactly: the two sentences that exist
    today are asserted verbatim, because a paraphrase is the drift the pin is for.
    """
    from scripts.automod import state as ST
    ledger = tmp_path / "no-ledger-here.jsonl"

    # (a) the gate's tests lock stayed busy for the whole queue. The queue itself is
    # `state.Lock.acquire_wait`, whose own polling is pinned by
    # `test_the_probe_queues_behind_the_gates_tests_rung_and_says_so`; what clause 2 pins
    # here is what the probe does with the `LockHeld` that ends that wait — its exact
    # wording and the two keys that must stay absent — so the refusal is raised at the
    # seam rather than waited out against a real 2 s poll loop.
    _disagreement_vault(vault)
    tree = guard_tree
    _budget_runs(monkeypatch, parallel={"seconds": 1.0})

    _real_slot = VG._wait_for_tests_slot

    def _busy(*args, **kw):
        # Either call signature: #2743 takes the queue off the run budget, after which
        # the call site passes nothing at all.
        raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

    monkeypatch.setattr(VG, "_wait_for_tests_slot", _busy)
    rep = _probe_here(tmp_path, tree, vault, budget_ledger=ledger)
    assert rep["reason"] == ("the gate's tests lock stayed busy for the whole queue: "
                             "canned: tests lock held by gate-SM_TEST"), rep
    assert "candidate" not in rep and "unadjudicated" not in rep, rep
    # The budget is settled before anything else runs, so a row that never launched a
    # run still answers "what was this probe allowed" — production's fallback figure,
    # since the only production caller passes no timeout of its own.
    assert rep["budget"] == 300.0 and str(rep["budget_source"]).startswith("fallback"), rep

    # (b) the proposed-vault run answered nothing. The canned lock refusal goes back
    # first, or every probe below inherits it.
    monkeypatch.setattr(VG, "_wait_for_tests_slot", _real_slot)
    _budget_runs(monkeypatch, parallel={"seconds": 300.0, "ran": 0,
                                        "note": "canned: timed out after 300s"})
    rep2 = _probe_here(tmp_path, tree, vault, budget_ledger=ledger)
    assert rep2["reason"] == ("the proposed-vault run answered nothing: "
                              "canned: timed out after 300s"), rep2["reason"]
    # `candidate` is PRESENT on this branch and has been since #2044 — the run was
    # launched, so its `ran: 0` is the fact the row carries: every one of the 26
    # `the proposed-vault run answered nothing` rows in `promotions.jsonl` (counted over
    # the whole store, 2026-10-08) carries a `candidate` block. What clause 2 protects
    # here is the rest: no `unadjudicated`, and
    # the sentence unchanged. Asserting absence here would be a claim about code that
    # does not exist, and the live ledger refutes it.
    assert rep2["candidate"]["ran"] == 0, rep2["candidate"]
    assert "unadjudicated" not in rep2, rep2
    assert rep2["budget"] == 300.0, rep2

    # (c) pytest-xdist is unusable, so the parallel run would serialise and time out.
    monkeypatch.setattr(VG, "_parallel_workers",
                        lambda python: (1, "canned: `import xdist` failed"))
    rep3 = _probe_here(tmp_path, tree, vault, budget_ledger=ledger)
    assert rep3["reason"].startswith("the selection was not run: canned: `import xdist` "
                                     "failed, and "), rep3
    assert "candidate" not in rep3 and "unadjudicated" not in rep3, rep3
    assert rep3["budget"] == 300.0, rep3


def test_the_budget_is_derived_from_measured_draw_cost_and_falls_back_to_exactly_300(
        tmp_path):
    """Clauses 3 and 4, on the derivation: both branches, the ceiling and its reason.

    A full adjudication is one complete parallel draw plus `PROPOSED_DRAWS +
    BASELINE_DRAWS` serial re-ask draws, and the ledger is the only place either cost is
    ever measured. A missing, unreadable or draw-less ledger must yield EXACTLY
    `PROBE_TIMEOUT_SECONDS`, because the fallback's whole job is to leave the probe
    behaving as it did before this shipped.

    This node is also #3718 clause 2: the fallback survives the widening of the branch
    above it, in every shape a missing input takes, and the ceiling that bounds the
    widened figure stays inside `Gate.SERIAL_MAX_WAIT` — the probe holds the gate's
    tests lock, and no fix to a too-small budget may buy a gate that times out on its
    own rung.
    """
    from scripts.automod.gate import Gate

    assert VG.PROPOSED_DRAWS + VG.BASELINE_DRAWS == 4, "the derivation's multiplier"

    # Measured, above the floor: 290 s is the shape of the widest live parallel draw
    # (292.6 s, 2026-10-06T17:57:25Z) and 20 s a re-ask draw wider than the ~2 s the
    # narrow ones measured. Both figures come from the ledger, and the sum clears the
    # 300 s floor, so the assertion below lands on the arithmetic and not the floor.
    led = _budget_ledger(tmp_path, [_drawn_row(290.0, 20.0)])
    budget, source = VG.probe_budget(ledger=led)
    assert budget == 290.0 + 4 * 20.0, source
    assert "parallel draw 290.0s" in source and "4 serial draws x 20.0s" in source, source

    # The floor is not the fallback: a cheap ledger derives, and still says measured.
    cheap, src = VG.probe_budget(ledger=_budget_ledger(tmp_path, [_drawn_row(10.0, 1.0)],
                                                       name="cheap.jsonl"))
    assert cheap == 300.0 and src.startswith("measured from"), src

    # The ceiling. Four re-ask draws as expensive as the parallel one derive 1,463 s from
    # the widest draw ever recorded, and the ceiling is the most the clause allows — because
    # the probe holds the gate's tests lock from winning the slot to its `finally`, and
    # the gate's own `tests` rung queues behind it up to `Gate.SERIAL_MAX_WAIT`. A
    # budget above that wait would make the probe the reason the gate times out on its
    # own rung, which is a worse failure than the skip this buys a way out of.
    wide, src = VG.probe_budget(ledger=_budget_ledger(tmp_path, [_drawn_row(292.6, 292.6)],
                                                      name="wide.jsonl"))
    assert VG.PROBE_BUDGET_CEILING_S == 1200.0, VG.PROBE_BUDGET_CEILING_S
    assert wide == VG.PROBE_BUDGET_CEILING_S \
        and f"capped at {VG.PROBE_BUDGET_CEILING_S:.0f}s" in src, src
    assert VG.PROBE_BUDGET_CEILING_S <= Gate.SERIAL_MAX_WAIT, Gate.SERIAL_MAX_WAIT

    # Missing input is exactly 300.0 in every shape it takes: an absent file, an
    # unreadable one (a directory where a file is named), and a ledger whose rows predate
    # this code and so carry no draw seconds at all.
    absent, why = VG.probe_budget(ledger=tmp_path / "absent.jsonl")
    assert absent == float(VG.PROBE_TIMEOUT_SECONDS) == 300.0, absent
    assert why.startswith(f"fallback `PROBE_TIMEOUT_SECONDS` ({VG.PROBE_TIMEOUT_SECONDS:.0f}s)"), why
    # Which side was missing is the useful half of the sentence, and on a ledger with
    # nothing on it BOTH names appear.
    assert "parallel" in why and "serial re-ask" in why, why
    # A ledger that measured the parallel draw and never a re-ask is NO LONGER this
    # branch (#3718 clause 1). The assertion here used to read
    # `assert "serial re-ask" in half_why and "parallel +" not in half_why`, pinning the
    # half-measured ledger to the fallback, and that pin is exactly what the item names
    # as the defect: the fallback sustained itself, because the 300 s it forced killed
    # the parallel draw at `ran: 0` and a dead draw reports no failures to re-ask, so
    # the serial cost whose absence justified the 300 s could never be measured again.
    half = _budget_ledger(tmp_path, [_drawn_row(235.9, None)], name="half.jsonl")
    half_budget, half_why = VG.probe_budget(ledger=half)
    assert not half_why.startswith("fallback"), half_why
    assert half_budget > VG.PROBE_TIMEOUT_SECONDS, half_why
    assert "parallel draw 235.9s" in half_why, half_why
    a_dir = tmp_path / "as-a-directory.jsonl"
    a_dir.mkdir()
    assert VG.probe_budget(ledger=a_dir)[0] == 300.0
    stale = _budget_ledger(tmp_path, [{"event": "vault_land",
                                       "created_at": "2026-10-08T00:00:00Z",
                                       "guards": {"state": "skipped", "seconds": 240.6,
                                                  "reason": "pre-#2383, no candidate"}}],
                           name="stale.jsonl")
    stale_why = VG.probe_budget(ledger=stale)[1]
    assert "parallel" in stale_why and "serial re-ask" in stale_why, stale_why

    # A caller that names a timeout outranks the measurement, and says which it is.
    assert VG.probe_budget(120.0, ledger=led) == (120.0, "caller-supplied `timeout=`")


def test_a_measured_parallel_draw_with_no_re_ask_cost_derives_above_the_fallback(tmp_path):
    """#3718 clause 1: the parallel side alone IS a measured cost, and is now used.

    The live control is the ledger row at 2026-11-01T19:22Z (commit `f49029208`,
    `skills/kg-mention-classifier/SKILL.md`): a parallel draw of 475.1 s that completed
    12,376 nodes inside a derived budget of 571.3 s. The next day that same path drew the
    301-file selection at `budget: 300.0` and reported `candidate.ran: 0` — because with
    no re-ask row inside the trailing 4 MB the derivation returned the constant, and the
    constant sits BELOW the cost of the run it budgets. Falling back on a missing serial
    side was therefore self-sustaining: a draw killed at 300 s reports no failures, a
    re-ask only happens for failures, and the serial cost whose absence set the 300 s
    could never be recorded again.

    The derived figure is the one cost the box measured, charged once per draw the A/B
    owes (`1 + PROPOSED_DRAWS + BASELINE_DRAWS`). The re-ask side is the unknown, and a
    re-ask draws ONE failing file where the parallel figure is the WHOLE selection, so
    this is the wide direction of error — and wide is the safe direction for a budget:
    too wide costs wall clock, too narrow answers nothing. The cap is untouched, so the
    probe still cannot hold the gate's tests lock past `PROBE_BUDGET_CEILING_S`.
    """
    led = _budget_ledger(tmp_path, [_drawn_row(475.1, None)])
    budget, source = VG.probe_budget(ledger=led)
    assert source.startswith("measured from"), source
    assert "parallel draw 475.1s" in source, source
    assert budget > VG.PROBE_TIMEOUT_SECONDS, budget
    assert budget >= 475.1, "not less than the draw it exists to fit"
    assert budget == VG.PROBE_BUDGET_CEILING_S, budget      # 5 x 475.1 s is past the cap
    assert "capped at " in source, source

    # The narrow end of the same branch. A cheap measured day must not come back tighter
    # than the standing constant — and must not come back AS it: `PARALLEL_ONLY_FLOOR_S`
    # is the constant plus the two reap terms `probe_wall_bound` already commits to, which
    # is what keeps a measured figure distinguishable from the fallback on the row that
    # carries it. The two were indistinguishable on 85 committed `ran: 0` rows.
    narrow, why = VG.probe_budget(ledger=_budget_ledger(tmp_path, [_drawn_row(10.0, None)],
                                                        name="narrow.jsonl"))
    assert VG.PARALLEL_ONLY_FLOOR_S == (VG.PROBE_TIMEOUT_SECONDS + VG.GROUP_TERM_GRACE_S
                                        + VG.REAP_DRAIN_S), VG.PARALLEL_ONLY_FLOOR_S
    assert narrow == VG.PARALLEL_ONLY_FLOOR_S > VG.PROBE_TIMEOUT_SECONDS, narrow
    assert narrow >= 10.0 and why.startswith("measured from"), why
    assert "parallel draw 10.0s" in why, why


def test_a_zero_test_proposed_draw_marks_the_heavy_rung_as_having_given_no_verdict(
        tmp_path, monkeypatch, vault, guard_tree):
    """#3718 clause 3: `ran: 0` still never refuses, and now says so in its own key.

    `scripts/automod/vault_guards.py:468` is a standing ruling — "A probe that cannot judge does NOT
    refuse: it records why and proceeds … Silence is what is not allowed" — so this is a
    marker and not a block. It is also what that ruling was never honoured WITH: 85
    `vault_land` rows had committed with `state: skipped`, `candidate.ran: 0` and
    `ok: true` by 2026-11-02, each of them a land the heavy rung never judged.
    """
    _prose(vault, SKILL_AT_FOUR, commit=True)
    _budget_runs(monkeypatch, parallel={"ran": 0, "seconds": 296.2,
                                        "note": "timed out after 296.2s"})
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert rep["candidate"]["ran"] == 0, rep["candidate"]
    assert rep["budget"] == 300.0 and str(rep["budget_source"]).startswith("fallback"), rep
    assert rep["heavy_rung_verdict"].startswith("no heavy-rung verdict"), rep
    assert "ran 0 tests" in rep["heavy_rung_verdict"], rep["heavy_rung_verdict"]


def test_a_draw_that_ran_but_could_not_attribute_its_failures_is_not_the_zero_test_shape(
        tmp_path, monkeypatch, vault, guard_tree):
    """#3718 clause 3's other half: the two skips stay two different SENTENCES.

    The item's own correction is that what the caller lacked was "a key separating 'the
    heavy rung ran nothing' from 'it ran and could not attribute'". Here the draw DID
    run — 4 s short of a re-ask, with two failures seen — so the row has a real
    denominator and `unadjudicated` ids, and the key it carries must not read like the
    zero-test one: a draw that judged 12,000 nodes is not a rung that judged nothing.

    #3925 answered that by keeping this shape marker-free and pinned it that way. #5009
    clause 4 reverses the exclusion — not the distinction — on the ledger: every one of
    the 185 landed rows that carry a `guards` dict is this shape or the zero-test one, so
    a key silent here was silent on the only lands it was written for. Both shapes now
    carry `heavy_rung_verdict`, and THIS node is what keeps them distinguishable without
    reading source: this one names the failures it SAW and never claims a draw ran 0
    tests or that no draw was launched.
    """
    _disagreement_vault(vault)
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 296.0,
                                                   "failed": [SEEN_A, SEEN_B]})

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert re_asked == [], "the re-ask ran, so this is not the budget-short shape"
    assert rep["candidate"]["ran"] >= 1 and rep["unadjudicated"] == [SEEN_A, SEEN_B], rep
    assert rep["heavy_rung_verdict"].startswith("no heavy-rung verdict"), rep
    assert "2 failure(s) it SAW" in rep["heavy_rung_verdict"], rep["heavy_rung_verdict"]
    assert "ran 0 tests" not in rep["heavy_rung_verdict"], rep["heavy_rung_verdict"]
    assert "no test draw" not in rep["heavy_rung_verdict"], rep["heavy_rung_verdict"]


def test_the_no_heavy_verdict_marker_reaches_the_land_row_and_the_land_result(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """#3718 clause 4, across both surfaces the clause names.

    One projection (`_guards_row`) feeds both, and this is a whole `land()`: the real
    guard path, the real vault commit, the real row on a real ledger, with only the pytest
    child stood in. The row is the shape the owed-check job scans with
    `grep vault_land ~/.local/state/lloyd-automod/promotions.jsonl`; the dict is serialised into
    the tool answer by `_vault_land_ok` (`agent_mcp/automod.py:257-261`), and the JSON
    round-trip below is only that dict's own shape — the hop through the real handler is
    crossed by
    `tests/test_automod_hardening.py::test_a_vault_land_answer_shows_the_agent_the_heavy_rung_ran_nothing`,
    which dispatches `automod_vault_land` and reads the marker off the payload that comes
    back.
    """
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _budget_runs(monkeypatch, parallel={"ran": 0, "seconds": 296.2,
                                        "note": "timed out after 296.2s"},
                 real_clock=True)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")

    out = V.land(["skills/foo/SKILL.md"], "#3718 a land over a draw that ran nothing",
                 item_id=None)

    assert out["ok"] is True, "the ruling is that a non-judging probe still commits"
    g = out["guards"]
    assert g["state"] == "skipped" and g["refuse"] is False, g
    assert g["candidate"]["ran"] == 0, g
    assert g["heavy_rung_verdict"].startswith("no heavy-rung verdict"), g
    assert json.loads(json.dumps(out))["guards"]["heavy_rung_verdict"] == \
        g["heavy_rung_verdict"], "the tool result is a JSON dump of this dict"
    row = _events("vault_land")[-1]
    assert row["ok"] is True and row["commit"] == out["commit"], row
    assert row["guards"]["heavy_rung_verdict"] == g["heavy_rung_verdict"], row["guards"]


def test_a_lock_busy_probe_that_launched_no_draw_marks_the_heavy_rung_as_answering_nothing(
        tmp_path, monkeypatch, vault, guard_tree):
    """#3925 clauses 1 and 5: the shape 15 committed rows wore as a green light.

    #3718's owed-check ruling (session 20261106_024106_owedcheck_b4b7,
    2026-11-06T10:44Z) said the lock-busy lands "DO get the same treatment" as the
    `ran: 0` lands and filed nothing. #3925's triage then counted what the gap cost:
    15 `vault_land` rows between that ruling and 2026-11-08T05:22Z whose probe never
    launched a draw, every one of them `ok: true` with a commit sha and none carrying
    `heavy_rung_verdict`, out of 105 lock-busy skips in the ledger. This node is that
    row with only the queue stood in — the `LockHeld` is raised at the seam
    `test_the_probe_queues_behind_the_gates_tests_rung_and_says_so` already pins, so what
    is measured here is what the probe does with the refusal, not the polling that ends.

    Clause 5 is pinned in the same node because it is the same observation from the other
    side: the fix adds a KEY and no word to that row, so the `reason` asserted verbatim
    here is byte-identical to the two existing pins in
    `test_a_skip_that_reached_no_completed_run_keeps_candidate_and_reason_untouched` and
    in the queue node above. A paraphrase would break a pin this change has no licence to
    touch, and the `_busy` stub repeats their canned holder for exactly that reason.
    """
    from scripts.automod import state as ST

    _disagreement_vault(vault)
    _budget_runs(monkeypatch, parallel={"seconds": 1.0})
    launched: list[int] = []
    canned_run = VG._run_selection

    def _counting_run(*args, **kw):
        launched.append(1)
        return canned_run(*args, **kw)

    monkeypatch.setattr(VG, "_run_selection", _counting_run)

    def _busy(*args, **kw):
        raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

    monkeypatch.setattr(VG, "_wait_for_tests_slot", _busy)
    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=tmp_path / "no-ledger-here.jsonl")

    # Clause 1, the shape: a skip that refuses nothing and holds no numbers.
    assert rep["state"] == "skipped" and rep["refuse"] is False, rep["reason"]
    assert launched == [], f"a lock-busy probe launched {len(launched)} draw(s)"
    assert "candidate" not in rep and "unadjudicated" not in rep, rep
    # Clause 1, the marker: it says the heavy rung issued no verdict, and says WHY.
    # "ran 0 tests" would be a lie about a draw that was never launched, so the two
    # families share the key and never the sentence.
    mark = rep["heavy_rung_verdict"]
    assert mark.startswith("no heavy-rung verdict"), rep
    assert "no test draw" in mark, mark
    assert "ran 0 tests" not in mark, mark
    # Clause 5: the wording the two existing pins hold, unchanged.
    assert rep["reason"] == ("the gate's tests lock stayed busy for the whole queue: "
                             "canned: tests lock held by gate-SM_TEST"), rep


def test_every_skip_that_never_launched_a_draw_carries_the_no_verdict_marker(
        tmp_path, monkeypatch, vault, guard_tree):
    """#3925 clause 2: the rule sits where every skip is written, not on one branch.

    `agreement` answers `skipped` from ten returns that exist before any child run does,
    and #3718 marked none of them — its one writer is after the launch, in the `ran: 0`
    branch, so it is not this family. The triage read the rest as the same row shape as
    the lock-busy one: `state: skipped`, no `candidate` block, and `ok: true` with a sha
    on the ledger. Each canned failure below drives one of those returns, and every shape
    is checked for its own `reason` first, because a shape that silently fired an earlier
    branch would stop covering the family its name claims.

    The `no test draw` sentence is asserted on all of them: a marker that could be
    reached only by the lock branch would leave the other nine reading as judged, which is
    the hole this item was filed for.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"

    # The nesting guard reads the env the suite runs under, so it is measured first and
    # cleared here rather than by the stand-ins below, which clear it as a side effect.
    monkeypatch.setenv(VG.NESTING_ENV, "1")
    nested = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    monkeypatch.delenv(VG.NESTING_ENV, raising=False)

    # One shared set of stood-in runs and clock, so no shape's skip depends on how long
    # a real `git worktree add` took the day the suite ran, and the queue for the gate's
    # tests lock is canned at 0.0 s so the shapes below reach the step they name.
    _budget_runs(monkeypatch, parallel={"seconds": 1.0}, queue_wait_s=0.0)
    monkeypatch.setattr(VG, "_parallel_workers", lambda python: (8, "canned: 8 workers"))

    no_tree = _probe_here(tmp_path, tmp_path / "no-such-tree", vault,
                          budget_ledger=ledger)
    with monkeypatch.context() as m:
        m.setattr(VG, "_parallel_workers",
                  lambda python: (1, "canned: `import xdist` failed"))
        no_xdist = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    no_room = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger,
                          timeout=2.0)
    with monkeypatch.context() as m:
        m.setattr(VG, "_copy_vault", lambda dest, live: "canned: no space left")
        no_mirror = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    with monkeypatch.context() as m:
        m.setattr(VG, "_copy_vault", lambda dest, live: None)
        m.setattr(VG, "baseline_vault",
                  lambda dest, live, paths: {"ok": False, "restored": [], "removed": [],
                                             "reason": "canned: HEAD has no such file"})
        no_baseline = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    with monkeypatch.context() as m:
        m.setattr(VG, "_copy_vault", lambda dest, live: None)
        m.setattr(VG, "baseline_vault",
                  lambda dest, live, paths: {"ok": True, "restored": [], "removed": [],
                                             "reason": ""})
        m.setattr(VG, "commit_proposal",
                  lambda mirror, paths, message: {
                      "ok": False,
                      "reason": "canned: the mirror refused the commit"})
        no_commit = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)

    shapes = [
        ("nesting guard", nested, "not run inside a test run or a probe child"),
        ("unreadable code tree", no_tree, "cannot read the code tree's HEAD at"),
        ("no pytest-xdist", no_xdist,
         "the selection was not run: canned: `import xdist` failed"),
        ("no room for a run in the budget", no_room,
         "no run fits what is left of the 2s probe budget"),
        ("the vault mirror failed", no_mirror,
         "cannot mirror the vault as proposed: canned: no space left"),
        ("the pre-land vault could not be built", no_baseline,
         "cannot build the pre-land vault: canned: HEAD has no such file"),
        ("the proposal commit was refused", no_commit,
         "cannot commit the proposal into the mirror: canned: the mirror refused"),
    ]
    for label, rep, why in shapes:
        assert rep["reason"].startswith(why), (label, rep["reason"])
        assert rep["state"] == "skipped" and rep["refuse"] is False, (label, rep)
        assert "candidate" not in rep, (label, rep)
        mark = rep.get("heavy_rung_verdict")
        assert mark is not None, (label, rep["reason"])
        assert mark.startswith("no heavy-rung verdict"), (label, mark)
        assert "no test draw" in mark and "ran 0 tests" not in mark, (label, mark)


def test_a_skip_on_the_pre_land_side_never_borrows_the_no_verdict_marker(
        tmp_path, monkeypatch, vault, guard_tree):
    """#3925 clause 3, as narrowed by #5009: the key never says "judged nothing" when
    the proposed side judged the failures fine and only the PRE-LAND side failed.

    Two skips are left under this node's rule, the baseline-side pair
    (`the pre-land run could not start`, `the pre-land run answered nothing`). Both
    carry a non-zero `candidate.ran` and a COMPLETED proposed side, and their failures
    were attributed against the vault as proposed — what could not run was the
    comparison that would have cancelled them. Marking those with the heavy-rung key
    would say the heavy rung judged nothing, which is the one sentence this key must
    never say.

    #5009 moved this node's third block — the parallel run that SAW failures and could
    not re-ask them — to
    `test_a_land_over_failures_it_saw_names_them_on_the_row_loudly`, which pins that
    shape WITH the key now. That is #3925's owed ruling being taken on the rows, not
    quietly dropped: the shape #3925 excluded as the rare exception turned out to be
    every one of the 185 landed `guards` dicts, so the key was silent on precisely the
    lands it most needed to speak about. The citation to this node's old name,
    `test_a_draw_that_ran_never_borrows_the_no_verdict_marker`, sits in
    `backlog/3925-give-the-lock-busy-vault-land-skip-the-no-verdict-.md`; the move is
    recorded on #5009.

    The last block is the contrast that keeps the two sentences from collapsing into one:
    the `ran: 0` draw, whose marker still says the draw ran nothing rather than that none
    was launched.

    What this node can refuse is the obvious over-reach — a `done()` that keys the marker
    on `state == "skipped"` alone. That rule marks both pre-land-side reports below (the
    first was measured: the node fails at block (a)'s assertion) while still passing the
    nodes that prove the marker appears, and it can only be told apart from the right rule
    by these two blocks.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"

    # (a) #3718's excluded family, now marked (#5009 clause 4): 2 failures seen, no
    # re-ask could start, so this land commits over them — and the key says THAT, not
    # that no draw was launched. Its own node owns the full row hop; this assertion is
    # here because the shapes below are all `skipped` and the difference between them is
    # what the key does or does not say.
    _budget_runs(monkeypatch, parallel={"seconds": 296.0, "failed": [SEEN_A, SEEN_B]},
                 queue_wait_s=0.0)
    not_re_asked = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert not_re_asked["reason"].startswith(
        "the serial re-ask of the parallel run's 2 failing node(s) could not start"), \
        not_re_asked["reason"]
    assert not_re_asked["candidate"]["ran"] >= 1, not_re_asked["candidate"]
    assert not_re_asked["unadjudicated"] == [SEEN_A, SEEN_B], not_re_asked
    assert "2 failure(s) it SAW" in not_re_asked["heavy_rung_verdict"], not_re_asked

    # (b) the pre-land side cannot start: 289.0 + 2 x 1.0 of a 300.0 s working budget
    # leaves 9.0 s, and 9.0 / 2 draws owed is 4.5 s, under the 5.0 s a draw needs.
    _budget_runs(monkeypatch, parallel={"seconds": 289.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                         {"seconds": 1.0, "failed": [SEEN_A]}],
                 base=[{"seconds": 1.0}], queue_wait_s=0.0)
    base_no_room = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert base_no_room["reason"].startswith(
        "the pre-land run could not start inside the 300s probe budget"), \
        base_no_room["reason"]
    assert base_no_room["proposed_runs"] == 2, base_no_room
    assert base_no_room["candidate"]["ran"] >= 1, base_no_room["candidate"]
    assert "heavy_rung_verdict" not in base_no_room, base_no_room

    # (c) the pre-land side ran and answered nothing.
    _budget_runs(monkeypatch, parallel={"seconds": 1.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                         {"seconds": 1.0, "failed": [SEEN_A]}],
                 base=[{"seconds": 1.0, "ran": 0, "note": "canned: collection died"}],
                 queue_wait_s=0.0)
    base_nothing = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert base_nothing["reason"].startswith(
        "the pre-land run answered nothing"), base_nothing["reason"]
    assert base_nothing["candidate"]["ran"] >= 1, base_nothing["candidate"]
    assert "heavy_rung_verdict" not in base_nothing, base_nothing

    # (d) the contrast: a launched draw that collected nothing keeps ITS sentence.
    _budget_runs(monkeypatch, parallel={"seconds": 296.2, "ran": 0,
                                        "note": "timed out after 296.2s"},
                 queue_wait_s=0.0)
    ran_zero = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert ran_zero["candidate"]["ran"] == 0, ran_zero["candidate"]
    assert "ran 0 tests" in ran_zero["heavy_rung_verdict"], ran_zero["heavy_rung_verdict"]
    assert "no test draw" not in ran_zero["heavy_rung_verdict"], ran_zero


def test_a_land_over_a_probe_that_launched_no_draw_still_commits_and_marks_the_row(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """#3925 clause 4, across both surfaces the clause names.

    A whole `land()`: the real probe path against fixture roots, the real vault commit,
    the real row on a real promotions ledger, with only the queue for the gate's tests
    lock stood in. Both surfaces are one projection (`_guards_row`), which already copies
    the key on truthiness alone and not on `candidate` being present — so the seam this
    change crosses is the report-to-row one, and nothing in `vault_round.py` moved. The
    hop this node still does not cross is the serialised tool answer, crossed by
    `tests/test_automod_hardening.py::test_a_vault_land_answer_shows_the_agent_the_heavy_rung_ran_nothing`.

    #3718's standing rule (`scripts/automod/vault_guards.py:468` — a probe which cannot judge
    does not `refuse` a land) forbids a refusal, so the marker is a signal and never a block:
    the half that must NOT change is the other one, `ok: true` with a commit sha. A node that
    only proved the marker would hide the fact that this change could have quietly turned 15
    lands a day into errors.
    """
    from scripts.automod import state as ST

    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _budget_runs(monkeypatch, parallel={"seconds": 1.0}, real_clock=True)

    def _busy(*args, **kw):
        raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

    monkeypatch.setattr(VG, "_wait_for_tests_slot", _busy)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n\n#3925 the queue gave up.\n")

    out = V.land(["skills/foo/SKILL.md"],
                 "#3925 a land over a probe that drew nothing", item_id=None)

    assert out["ok"] is True, "the ruling is that a non-judging probe still commits"
    assert out["commit"], out
    g = out["guards"]
    assert g["state"] == "skipped" and "candidate" not in g, g
    assert g["heavy_rung_verdict"].startswith("no heavy-rung verdict"), g
    assert "no test draw" in g["heavy_rung_verdict"], g
    assert json.loads(json.dumps(out))["guards"]["heavy_rung_verdict"] == \
        g["heavy_rung_verdict"], "the tool result is a JSON dump of this dict"
    row = _events("vault_land")[-1]
    assert row["ok"] is True and row["commit"] == out["commit"], row
    assert row["guards"]["state"] == "skipped", row["guards"]
    assert "candidate" not in row["guards"], row["guards"]
    assert row["guards"]["heavy_rung_verdict"] == g["heavy_rung_verdict"], row["guards"]


def test_the_row_shows_the_budget_and_the_cost_of_every_draw_side_by_side(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """Clause 4 on the row: budget beside elapsed, and every draw's own cost.

    `_guards_row`'s own docstring said a re-ask block's `note`, `seconds` and `files`
    "stay off the row on purpose", reasoning that the note's content is already in
    `reason`. The seconds went with it, and they are the measurement the item needed: on
    the 2026-10-07T17:15:16Z row `parallel_retry` reported `ran: 0` and nothing else, so
    "re-asked and collected nothing" and "re-asked and timed out at 53% of collection"
    shared one shape — only the report's truncated excerpt told them apart, and the
    excerpt is not on the row. And no row ever carried a `budget`, so the 300 s a skip
    ran out of existed only inside its `reason` prose.

    This is the shape a real `land()` takes when the serial re-ask clears the failure:
    the proposed side attributed it, the pre-land side never runs, and the row owes the
    fallback budget beside the cost of the two draws that DID run. The companion node
    `test_a_row_that_ran_both_sides_carries_the_derived_budget_and_every_draw_cost` is
    the other shape — all four draws, and a budget the ledger measured rather than the
    standing default, which nothing else in the suite puts on a row.
    """
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    _budget_runs(monkeypatch, parallel={"seconds": 245.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 7.5}, {"seconds": 6.25}], real_clock=True)
    _prose(vault, "---\nname: foo\n---\nstores: 5\n")

    out = V.land(["skills/foo/SKILL.md"], "#2383 the row shows every draw", item_id=None)

    g = _events("vault_land")[-1]["guards"]
    assert out["ok"] is True and g["state"] == "checked", g
    assert g["budget"] == 300.0 and g["seconds"] < g["budget"], g
    # Named input, not fixture side-effect: `land()` opens its own ledger, so the figure
    # is only reproducible if the row says WHICH ledger was read and what was missing
    # from it — here a real `vault_land` row from the node's own earlier land, holding a
    # parallel draw but no serial re-ask cost, so `serial` is the named gap.
    assert str(g["budget_source"]).startswith("fallback"), g
    assert str(S.LEDGER_PATH) in str(g["budget_source"]), g
    for key, secs in (("parallel_retry", 7.5), ("parallel_retry_2", 6.25)):
        assert g[key]["seconds"] == secs, (key, g[key])
    assert g["candidate"]["seconds"] == 245.0, g["candidate"]
    # The re-ask went green, so the failure WAS attributed on the proposed side: no
    # pre-land draw is launched for an attributed failure, and naming one on this row
    # (or naming the node `unadjudicated`) would claim the opposite of what the draws
    # concluded.
    assert "baseline" not in g and "unadjudicated" not in g, g
    assert g["parallel_only_failures"] == [SEEN_A], g

def test_a_row_that_ran_both_sides_carries_the_derived_budget_and_every_draw_cost(
        tmp_path, monkeypatch, vault, guard_tree):
    """Clause 4's other half: the one row that holds all four draws, on a derived budget.

    The `land()` in the node above attributes its failure on the proposed side, so the
    pre-land side never launches and its row can only ever carry two draw costs against
    the fallback 300.0. A node that is red on both the re-ask draws and green on both
    pre-land draws is the shape that runs all four, and `budget` on that row has to be
    the derived figure beside four per-draw costs — the pair the item asked to be read
    side by side. `_guards_row` is the single writer of the row, and the node above
    exercises that projection end to end through `land()`, so what is stood in here is
    the runs, not the projection.

    The ledger measured 290 s of parallel draw and 20 s of re-ask draw, so the budget is
    290 + 4 x 20 = 370 s: above the 300 s floor, and a figure the standing default could
    never have produced. The draws then cost 296 + 8 + 7 + 4 + 3 = 318 s of it, which is
    the arithmetic the fallback budget could not have held.
    """
    _disagreement_vault(vault)
    _budget_runs(monkeypatch, parallel={"seconds": 296.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 8.0, "failed": [SEEN_A]},
                         {"seconds": 7.0, "failed": [SEEN_A]}],
                 base=[{"seconds": 4.0}, {"seconds": 3.0}], real_clock=True)

    rep = _probe_here(tmp_path, guard_tree, vault,
                      budget_ledger=_budget_ledger(tmp_path, [_drawn_row(290.0, 20.0)],
                                                   name="measured.jsonl"))
    row = V._guards_row(rep)

    assert rep["state"] == "checked" and rep["refuse"] is True, rep["reason"]
    assert row["budget"] == 370.0, row
    # #5013 clause 2 rewrote this assertion at the end-to-end node that runs the real
    # probe. It read `assert "budget_source" not in row` and argued the absence was the
    # signal — "its absence is what says this budget was measured". That is the reading a
    # missing key cannot carry: the same absence says the code did not write the field,
    # which is what it had been saying on every row for the whole life of the ledger. The
    # origin now names the branch that granted the figure on every branch, and it is
    # pinned here off a report the probe really built, not a fixture.
    assert rep["budget_origin"] == "derived", rep["budget_source"]
    assert row["budget_origin"] == "derived", row
    assert "budget_source" not in row, (
        "the origin is on the row; the derivation prose — ledger path, per-draw "
        "figures, arithmetic — is the detail that stays off it")
    assert "budget_clamped" not in row, (
        f"370.0 s derived against the {VG.PROBE_BUDGET_CEILING_S} s ceiling: the ceiling "
        "did not bind, and a "
        "marker written on every row would say otherwise")
    # Clause 3 and 4 on the same real report: one node re-asked, so the first draw names
    # that node id over the one file it lives in and the second names the file itself —
    # `targets` 1 over `files` 1 both times, which is what a one-node re-ask looks like.
    assert rep["retry_scope"] == "node", rep
    assert row["retry_scope"] == "node", row
    assert (row["parallel_retry"]["targets"], row["parallel_retry"]["files"]) == (1, 1)
    assert (row["parallel_retry_2"]["targets"], row["parallel_retry_2"]["files"]) == (1, 1)
    # What `row["seconds"]` is on this clock: `_OffsetClock` adds each stood-in draw's
    # cost to the REAL clock rather than freezing time, so the figure is 318 s of charged
    # draw cost PLUS whatever the box actually spent preparing — two vault mirrors and a
    # probe worktree — and both bounds are chosen for that: the lower one is the charged
    # total alone, the upper one leaves the ~52 s between the 318 s of runs and the 370 s
    # the ledger measured for the probe's own work. Against the standing 300.0 that same
    # probe is a skip, which is the failure this whole clause exists to make countable.
    assert sum(row[k]["seconds"] for k in ("candidate", "parallel_retry",
                                           "parallel_retry_2", "baseline",
                                           "baseline_2")) == 318.0, row
    assert 318.0 <= row["seconds"] < row["budget"], row
    assert row["proposed_runs"] == 2 and row["baseline_runs"] == 2, row
    for key, secs in (("candidate", 296.0), ("parallel_retry", 8.0),
                      ("parallel_retry_2", 7.0), ("baseline", 4.0),
                      ("baseline_2", 3.0)):
        assert row[key]["seconds"] == secs, (key, row[key])
    # The failure WAS attributed — red on both proposed draws, green on both pre-land
    # draws — which is a refusal, and a refusal never has anything left unadjudicated.
    assert "unadjudicated" not in row and row["nodes"] == [SEEN_A], row


# ── #2421: a grader the transport lost is not a verdict on the change ────────
#
# Item #2410's vault edit was written, every clause verified against the working
# tree, and then a `finalizer failed: ReadTimeout` from the grading turn was recorded
# `kind: skipped`, `blocking: false` — which fell through to `git commit` for a
# contract the grader had not read, and on the item's second such row reverted the
# edit. `grep -c 'Annotated 2026-10-08 (#2410)' memory/mental-models.md` was still 0
# the day this was filed. The clauses below pin the four properties that were missing
# (a marker, an unspent attempt, no revert, no commit) plus the bound that keeps a
# re-offer from becoming an endless retry against dead transport.
#
# Every node here fakes the transport at `review.run_grader`, the one function that
# POSTs to the live backend, and runs the REAL `grade_vault` and the REAL `land()` on
# top of it. The fault this item is about arrives off the wire, through
# `grade_vault`'s classifier, into `land()`'s ledger write: stubbing either module
# would pin a call graph instead of the behaviour.
#
#: The incident verbatim. Ledger row 21830 at 2026-10-08T13:03:02Z carries
#: `findings: "[…] grader did not answer: finalizer failed: ReadTimeout:  [2 grading
#: generations issued]"`, transcribed on item #2421 from promotions.jsonl line 21830 —
#: the store itself is over `WITNESS_MAX_BYTES`, so it is quoted here, never opened.
READ_TIMEOUT_2421 = "finalizer failed: ReadTimeout: "

#: Three more spellings out of `app.autonomy._INFRA_EXC_NAMES`, because the rule is
#: over that FAMILY: a name added there has to be an outage here with no edit to
#: `review.py`, which is what reading the set through the same door buys (#1807).
OTHER_INFRA_ERRORS = [
    "finalizer failed: ConnectError: [Errno 111] Connection refused",
    "finalizer failed: PoolTimeout: ",
    "finalizer failed: StreamStalledError: stream produced nothing for 120.0s",
]


def _edit_skill(vault: Path, tag: str) -> str:
    """Stage a REAL edit of `skills/foo/SKILL.md` and return the bytes it should hold.

    Each call names a different heading, so the working tree always differs from
    whatever the vault last committed. That matters here for the same reason
    `COMMITTED_SKILL` matters to the revert tests above: a re-landed node that wrote
    the same bytes again would be staging a no-op, and `revert_paths` reports every
    tracked path it checks out, so 'the edits are still in place' and an empty
    `git status --porcelain` could both hold with none of my bytes at stake.
    """
    body = COMMITTED_SKILL + f"\n## {tag}\n"
    (vault / "skills" / "foo" / "SKILL.md").write_text(body, encoding="utf-8")
    return body


@pytest.mark.parametrize("error", [READ_TIMEOUT_2421] + OTHER_INFRA_ERRORS,
                         ids=["read-timeout-verbatim", "connect-error", "pool-timeout",
                              "stream-stalled"])
def test_a_transport_fault_on_the_grader_is_recorded_as_an_outage(vault, items, monkeypatch,
                                                                  error):
    """Clause 1, positive half: the marker, and nothing that reads as a judgement.

    `grader_outage: true` beside `clauses: []` and `blocking: false` is the
    machine-readable form of 'the wire failed, not the change' — the fact the
    2026-10-08 rows could not express. `review_grader_failed: true` is #2263's mark
    for a grading the grader WAS given and could not hold, and borrowing that for a
    timeout is precisely how the two came to spend one item's budget.
    """
    write_item(items, 640, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": error})
    _edit_skill(vault, "under review")
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#640)", item_id=640)
    rows = _rows("vault_review", 640)
    assert len(rows) == 1, rows
    row = rows[0]
    assert row["kind"] == RV.GRADER_OUTAGE and row["grader_outage"] is True, row
    assert row["blocking"] is False and row["clauses"] == [], row
    assert row["reverted"] == [], row
    assert "review_grader_failed" not in row, (
        "an outage is not a divergence: the #2263 mark stays with the shape it names")
    assert error in row["review_reason"], row["review_reason"]
    assert "clause(s) 1, 2, 3" in row["review_reason"], (
        "the row has to name which clauses went ungraded, or the next reader cannot "
        f"tell a partial grading from a lost one: {row['review_reason']}")


@pytest.mark.parametrize("key", ["bare-503", "503-after-wait", "unusable-object",
                                 "diverged-is-not-an-outage"])
def test_the_abstentions_and_the_divergence_carry_no_outage_marker(vault, items, monkeypatch,
                                                                   key):
    """Clause 1, negative half: the marker is a class, not a synonym for 'no answer'.

    A bare `backend 503` is the one that looks most like a transport fault and is
    deliberately NOT one: `run_grader` already waits out an unavailable backend
    before it reports, that case is owned by its own retry loop and #1736's
    fail-fast, and no exception name appears in the sentence. `diverged` runs the
    other way — a grading the grader was given and could not hold, blocking per
    #2263/#2341 — and it belongs in this list because the new classifier is checked
    AFTER it, so a divergence can never be re-labelled into an un-spent outage and
    quietly land a verdict-less contract.
    """
    stubs = {
        "bare-503": lambda: {"ok": False, "error": "backend 503"},
        "503-after-wait": lambda: {"ok": False,
                                   "error": "backend 503 (backend still unavailable "
                                            "after 900.0s of 900.0s)"},
        "unusable-object": lambda: {"ok": True, "structured": {"premise": "?"}},
        "diverged-is-not-an-outage": lambda: {"ok": False, "error": DIVERGED_AT_8192},
    }
    write_item(items, 641, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: stubs[key]())
    _edit_skill(vault, "under review")
    try:
        V.land(["skills/foo/SKILL.md"], "skill: foo (#641)", item_id=641)
    except V.VaultRoundError:
        pass                              # `diverged` refuses at attempt 1; the rest land
    rows = _rows("vault_review", 641)
    assert len(rows) == 1, rows
    assert "grader_outage" not in rows[0], rows[0]
    if key == "diverged-is-not-an-outage":
        assert rows[0]["kind"] == RV.GRADER_DIVERGED and rows[0]["blocking"] is True
        assert rows[0]["review_grader_failed"] is True, "the #2341 rail is unchanged"
    else:
        assert rows[0]["kind"] == "skipped" and rows[0]["blocking"] is False, rows[0]


def test_an_abstention_before_the_grader_is_called_carries_no_outage_marker(vault, items,
                                                                           monkeypatch):
    """Clause 1's remaining abstentions: none of them ever reaches the wire.

    `GRADER is None` (the module CLI and `autoresearch promote`), an item whose file
    carries no acceptance clauses, and a land bound to no item at all. The first two
    return their own #955 wordings before `run_grader` runs and the third writes no
    review row whatsoever, so `run_grader` is patched to RAISE here: that makes
    'these never touch the transport' a measured fact rather than a reading of the
    source, and any of the three acquiring the marker would mean the outage class had
    swallowed an abstention nobody asked it about.
    """
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("hit the wire")))
    monkeypatch.setattr(V, "GRADER", None)
    _edit_skill(vault, "cli land")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo (#643)", item_id=643)
    assert out["ok"] is True and out["review"] == "skipped", out
    row = _rows("vault_review", 643)[-1]
    assert row["kind"] == "skipped" and "grader_outage" not in row, row

    write_item(items, 644, [])
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    _edit_skill(vault, "no clauses")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo (#644)", item_id=644)
    assert out["ok"] is True and out["review"] == "skipped", out
    row = _rows("vault_review", 644)[-1]
    assert "item #644 has no acceptance clauses" in row["review_reason"], row
    assert "grader_outage" not in row, row

    _edit_skill(vault, "unbound land")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo, no item bound")
    assert out["ok"] is True, out
    assert [r for r in _rows("vault_review", 0) if r.get("grader_outage")] == []


def test_a_grader_outage_spends_no_review_attempt_even_behind_a_spent_one(vault, items,
                                                                          monkeypatch):
    """Clause 2: the attempt budget is about the change, and the transport spent none.

    The item first spends one attempt the honest way — a divergence that survives
    shrinking, which `test_a_divergence_that_survives_shrinking_still_spends_an_attempt`
    pins at 1 and then 2. Three outage lands on top of that have to leave the number
    at exactly 1. `VAULT_REVIEW_MAX` is 2, so a fourth event of either class decides
    the item's fate, and the whole cost of the 2026-10-08 incident is that two
    timeouts were two of those events. The ordinal `attempt` each outage row carries
    therefore stays at 2 — one spent divergence plus this review — through all three
    lands, where on the 2026-10-08 shape it went 1 then 2 and the second one reverted.
    """
    write_item(items, 642, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": DIVERGED_AT_8192})
    _edit_skill(vault, "diverged first")
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#642)", item_id=642)
    assert V._vault_review_attempts(642) == 1, "the divergence still spends an attempt"
    assert V._vault_review_outages(642) == 0, "…and does not feed the outage streak"
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": READ_TIMEOUT_2421})
    for n in (1, 2, 3):
        _edit_skill(vault, f"outage {n}")
        with pytest.raises(V.VaultRoundError):
            V.land(["skills/foo/SKILL.md"], f"skill: foo again ({n}) (#642)", item_id=642)
        assert V._vault_review_attempts(642) == 1, (
            f"outage {n} spent an attempt: {V._vault_review_attempts(642)}")
        assert _rows("vault_review", 642)[-1]["attempt"] == 2, (
            f"outage {n} moved the item's attempt ordinal: "
            f"{_rows('vault_review', 642)[-1]['attempt']}")
    assert V._vault_review_outages(642) == 3, "…while the outage streak did count them"


def test_a_grader_outage_leaves_the_staged_edit_and_says_so(vault, items, monkeypatch):
    """Clause 3: the bytes the transport could not judge stay exactly where they are.

    Three consecutive outage lands. What moves is the streak (1, 2, 3); what must not
    move is anything about the edit — the file still holds the edited bytes,
    `git status --porcelain` still lists the path as modified, `reverted` is empty on
    the row, and the refusal the caller sees says the edits are in place. The second
    half of the 2026-10-08 loss was not the timeout, it was `reverted:
    ["memory/mental-models.md"]` on a row whose grader had never read a clause. The
    attempt number cannot rise here (clause 2 pins that), so the axis this varies is
    the outage count, and each of the three is asserted.
    """
    write_item(items, 645, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": READ_TIMEOUT_2421})
    for n in (1, 2, 3):
        want = _edit_skill(vault, f"verified edit {n}")
        assert V._git("status", "--porcelain").stdout.strip() == "M skills/foo/SKILL.md", n
        with pytest.raises(V.VaultRoundError) as ei:
            V.land(["skills/foo/SKILL.md"], f"skill: foo ({n}) (#645)", item_id=645)
        row = _rows("vault_review", 645)[-1]
        assert row["grader_outage_streak"] == n, row
        assert row["reverted"] == [], row
        assert (vault / "skills" / "foo" / "SKILL.md").read_text() == want, n
        assert V._git("status", "--porcelain").stdout.strip() == "M skills/foo/SKILL.md", n
        assert "the edits are still in place" in str(ei.value), ei.value
        assert "nothing was committed or reverted" in str(ei.value), ei.value


def test_a_grader_outage_never_commits_where_a_mixed_surface_abstention_still_does(vault,
                                                                                   items,
                                                                                   monkeypatch):
    """Clause 4: the fall-through that made an outage committable is closed, and only it.

    Same `kind` family, same `blocking: false`, opposite outcome — because the two
    facts are opposite. A `skipped` on policy (mixed surface) means a vault verdict
    for this item will never exist, and refusing it would strand the vault half of
    every mixed item, so that route keeps landing: item #2415's `skipped` at ledger
    row 21817 became a `vault_land ok: true` at 21825, and that was right. A
    `grader_outage` means the grader was asked and the wire dropped the answer, so the
    land raises before `_git("commit", …)` and the only rows written are review rows:
    no `ok: true` for the outage item, and its HEAD unchanged from the moment the land
    began — which is exactly the first-attempt route #2421's triage found live at
    `vault_round.py:1321-1322`, where `verdict_shortfall` was computed only once the
    cap was reached.
    """
    from scripts.automod import backlog as B
    write_item(items, 646, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": READ_TIMEOUT_2421})
    _edit_skill(vault, "must not commit")
    head = _vault_head(vault)
    with pytest.raises(V.VaultRoundError):
        V.land(["skills/foo/SKILL.md"], "skill: foo (#646)", item_id=646)
    assert _vault_head(vault) == head, "an outage landed the edit it could not grade"
    assert _rows("vault_land", 646) == [], "an outage owes no land row of any kind"
    # Across the ledger seam: the finalizer that CLOSES a vault item reads only
    # `ok` land rows (`backlog.vault_review_outcome`), so with no land row at all the
    # item cannot be marked done on the strength of a grading that never happened.
    # `test_vault_surface_churn.py::…` pins the same reader for a sha with no row;
    # this is that reader facing the row shape #2421 introduced.
    assert B.vault_review_outcome(S.LEDGER_PATH, [head]) is None, (
        "an ungraded outage closed the item it failed to grade")

    write_item(items, 647, SIX)
    _ev(event="backlog_triage", item_id=647, verdict="confirmed", surface="mixed",
        acceptance="x", acceptance_clauses=SIX)
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", MIXED_ABSTENTION, []))
    _edit_skill(vault, "mixed surface half")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo (#647)", item_id=647)
    assert out["ok"] is True and out["review"] == "skipped", out
    assert _vault_head(vault) != head, "the mixed-surface abstention stopped committing"
    land = _rows("vault_land", 647)[-1]
    assert land["ok"] is True and land["review"] == "skipped", land
    assert "grader_outage" not in _rows("vault_review", 647)[-1]


def test_grader_outages_are_re_offered_three_deep_and_the_fourth_refuses_the_land(vault,
                                                                                 items,
                                                                                 monkeypatch):
    """Clause 5: re-offer is bounded, and the bound is on CONSECUTIVE outages.

    Three outage lands leave nothing but review rows. The fourth writes the one
    `vault_land ok: false`, names the outage as the cause, and still does not revert —
    the refusal is the record and the bytes stay for the next implement turn or for a
    person. Then the half that makes `consecutive` the right word: two outages, a
    grader that answers, three more outages, and the item is STILL re-offerable,
    because a transport that flapped three times over a month is not an item that has
    exhausted anything. Six lands, one `ok: true` (the pass), zero refusals.
    """
    write_item(items, 648, FIVE)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": READ_TIMEOUT_2421})
    for n in (1, 2, 3):
        _edit_skill(vault, f"re-offer {n}")
        with pytest.raises(V.VaultRoundError) as ei:
            V.land(["skills/foo/SKILL.md"], f"skill: foo ({n}) (#648)", item_id=648)
        assert f"{n}/3 consecutive outages" in str(ei.value), ei.value
    assert _rows("vault_land", 648) == [], "three deep must not refuse the land yet"

    _edit_skill(vault, "fourth outage")
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "skill: foo (4) (#648)", item_id=648)
    assert "4/3 consecutive outages" in str(ei.value), ei.value
    assert "still in place" in str(ei.value), ei.value
    lands = _rows("vault_land", 648)
    assert len(lands) == 1 and lands[0]["ok"] is False, lands
    assert lands[0]["review"] == RV.GRADER_OUTAGE
    assert READ_TIMEOUT_2421 in lands[0]["review_reason"], lands[0]["review_reason"]
    assert "grader unreachable 4 times running" in lands[0]["errors"][0], lands[0]["errors"]
    assert lands[0]["reverted"] == [] and lands[0]["landing_clauses"] == [], lands[0]
    assert (vault / "skills" / "foo" / "SKILL.md").read_text().endswith("fourth outage\n")
    assert V._vault_review_attempts(648) == 0, "hitting the bound spent no attempt either"

    # …and the half that makes `consecutive` the operative word, measured on the SAME
    # item that just exhausted its streak: the grader answers, the pass lands, and
    # three fresh outages have to start the count at 1 again. Totalling instead of
    # streaking would read 5, 6, 7 here and refuse all three — a backend that flapped
    # three times in a month permanently refusing an item whose grader now answers,
    # which is the failure mode a bound must not introduce.
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: _met_vault_answer(_five_clause_asked(kw["prompt"])))
    _edit_skill(vault, "the grader answers")
    out = V.land(["skills/foo/SKILL.md"], "skill: foo, graded (#648)", item_id=648)
    assert out["ok"] is True and out["review"] == "pass", out
    assert V._vault_review_outages(648) == 0, "a real grading ends the streak"
    # Two land rows exist for this item now: the refusal above, and this commit.
    assert [r["ok"] for r in _rows("vault_land", 648)] == [False, True], _rows("vault_land", 648)
    monkeypatch.setattr(RV, "run_grader", lambda **kw: {"ok": False, "error": READ_TIMEOUT_2421})
    for n in (1, 2, 3):
        _edit_skill(vault, f"after the pass {n}")
        with pytest.raises(V.VaultRoundError) as ei:
            V.land(["skills/foo/SKILL.md"], f"skill: foo ({n}) (#648)", item_id=648)
        assert f"{n}/3 consecutive outages" in str(ei.value), (
            f"outage {n} after a real grading did not restart the count: {ei.value}")
    assert V._vault_review_outages(648) == 3
    assert [r["ok"] for r in _rows("vault_land", 648)] == [False, True], (
        "a streak broken by a real grading must not carry over into a second refusal")


# ===========================================================================
# #2437: a refused land must not revert a completion's run stamps away.
#
# `revert_paths` used to end in a bare `git checkout HEAD -- <path>` for every
# tracked path, so an `autonomy/*.md` that the scheduler had stamped AFTER HEAD
# came back with the round's edit gone and the run's `last_run`, `last_attempt`
# and `next_run` gone with it — and the ledger row said only the path. Two
# `vault_land` rows dated 2026-10-05 name an `autonomy/*` path reverted that way,
# and the loss is durable for exactly the tasks that never run again.
#
# #3146 widens the preserved set from three to four: `updated` joins
# `last_run`/`last_attempt`/`next_run`, because keeping the three while restoring
# HEAD's older `updated` is what leaves `app/autonomy.py:117` and `:4534` reading a
# stale age witness off a task whose run already finished.
# ===========================================================================

T0 = "2026-10-01T00:00:00Z"
T1 = "2026-10-08T17:53:20.337968+00:00"
T1_NEXT = "2026-10-08T21:53:20.337968+00:00"

#: #3146: `updated` joins the preserved set because `app/autonomy.py:117` and
#: `app/autonomy.py:4534` age a task off that field alone. It is held distinct from
#: `T1` on purpose: dispatch stamps it on its own (`app/autonomy.py:4563`,
#: `status="in_progress", updated=now_iso`), so in the live tree it is a different
#: instant from the completion, and a distinct value is what lets the ledger node
#: below tell `updated` and `last_run` apart instead of accepting either.
T1_UPDATED = "2026-10-08T17:53:19.000000+00:00"

#: HEAD's copy of the task: all four stamps at T0, and `# task` as the body.
TASK_T0 = ("---\nid: 1\nstatus: up_next\n"
           f"last_run: '{T0}'\nlast_attempt: '{T0}'\nnext_run: '{T0}'\n"
           f"updated: '{T0}'\n"
           "---\n# task\n")


def _task_file(last_run: str, last_attempt: str, next_run: str,
               updated: "str | None",
               body: str = "# task, edited by the round") -> str:
    """A worktree copy of the task with each of the four stamps written as given.

    The scalars are passed as raw text — quoted, bare, or nonsense — because the
    spelling is what decides whether a stamp can be ordered against HEAD's. Pass
    `updated=None` for the one-side-missing shape: a worktree copy carrying no
    `updated:` line at all, the state 3 of the 49 live task files is in (46 carry
    the field — `grep -l "^updated:" autonomy/*.md | wc -l`).
    """
    stamp_lines = (f"last_run: {last_run}\nlast_attempt: {last_attempt}\n"
                   f"next_run: {next_run}\n")
    if updated is not None:
        stamp_lines += f"updated: {updated}\n"
    return "---\nid: 1\nstatus: up_next\n" + stamp_lines + "---\n" + body + "\n"


def _commit_task_at_head(vault, text: str) -> str:
    """Commit `text` as `autonomy/1-task.md` and return those committed bytes."""
    (vault / "autonomy" / "1-task.md").write_text(text, encoding="utf-8")
    git(vault, "add", "-A", "--", "autonomy/1-task.md")
    git(vault, "commit", "-q", "-m", "task stamped at T0")
    return git(vault, "show", "HEAD:autonomy/1-task.md").stdout


def _refused_land(paths):
    """Refuse a land by breaking a file that is not the task, and return the row.

    The refusal has to come from somewhere the stamps are not: `last_run` and
    friends are scheduler OUTPUT, absent from `SCHEDULE_STATE_FIELDS`, so dirty
    stamps alone never refuse a land and would let these nodes pass with the
    route never reaching `revert_paths` at all.
    """
    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land(list(paths), "task: an activity note", item_id=None)
    return _events("vault_land")[-1]


def _broken_backlog(vault):
    (vault / "backlog" / "9-item.md").write_text("---\nid: [unclosed\n---\n# item\n",
                                                 encoding="utf-8")


def test_a_refused_land_keeps_run_stamps_that_are_newer_than_head(vault):
    """Clause 1: HEAD's bytes come back, except four lines that must not.

    HEAD holds all four stamps at 2026-10-01; the worktree holds a round edit and
    all four advanced to 2026-10-08, `updated` to an instant 1.34 s before the
    completion's because dispatch stamps it on its own. That is exactly the shape
    `autonomy/24-data-pipeline.md` was in when this was triaged (an uncommitted
    13:31:18 -> 17:53:20 advance). After the refusal the file is HEAD's, line for
    line, and the only lines that differ are the four stamp lines.
    """
    head_bytes = _commit_task_at_head(vault, TASK_T0)
    (vault / "autonomy" / "1-task.md").write_text(
        _task_file(f"'{T1}'", f"'{T1}'", f"'{T1_NEXT}'", f"'{T1_UPDATED}'"),
        encoding="utf-8")
    _broken_backlog(vault)
    row = _refused_land(["autonomy/1-task.md", "backlog/9-item.md"])

    after = (vault / "autonomy/1-task.md").read_text(encoding="utf-8")
    assert "# task, edited by the round" not in after, "the round's own edit survived"
    head_lines, after_lines = head_bytes.splitlines(), after.splitlines()
    assert len(after_lines) == len(head_lines), "the revert added or dropped a line"
    changed = {line.split(":")[0]: line
               for line in (b for a, b in zip(head_lines, after_lines) if a != b)}
    assert set(changed) == set(V.RUN_STAMP_FIELDS), (
        f"only the four stamps may come back newer, and these did: {sorted(changed)}")
    assert changed["last_run"] == f"last_run: '{T1}'"
    assert changed["last_attempt"] == f"last_attempt: '{T1}'"
    assert changed["next_run"] == f"next_run: '{T1_NEXT}'"
    assert "updated" in changed, (
        "#3146: `updated` is the field `app/autonomy.py:117` and `:4534` age a task "
        "off, so letting it fall back to HEAD's while the other three come back is "
        f"the bug itself. Changed lines: {sorted(changed)}")
    assert changed["updated"] == f"updated: '{T1_UPDATED}'", changed["updated"]
    fm = V._front_matter_map(after)
    assert fm["last_run"] == T1 and fm["next_run"] == T1_NEXT, fm
    assert fm["updated"] == T1_UPDATED, fm
    assert row["ok"] is False and row["reverted"][0].startswith("autonomy/1-task.md"), (
        "the refusal that kept the stamps has to be the row that says so", row["reverted"])


@pytest.mark.parametrize("stamps,kept", [
    # Every stamp older than HEAD's: the worktree is behind, HEAD wins. `updated`
    # older with it, so #3146's field loses to HEAD exactly as the other three do.
    (dict(last_run="'2026-09-30T00:00:00Z'", last_attempt="'2026-09-30T00:00:00Z'",
           next_run="'2026-09-30T05:00:00Z'", updated="'2026-09-30T00:00:00Z'"), []),
    # Byte-identical stamps: nothing was advanced, so nothing is kept.
    (dict(last_run=f"'{T0}'", last_attempt=f"'{T0}'", next_run=f"'{T0}'",
          updated=f"'{T0}'"), []),
    # Naive worktree stamps beside HEAD's offset-bearing ones: later in wall
    # clock terms, but unorderable, and assuming UTC is not proof.
    (dict(last_run="2026-10-08T17:53:20", last_attempt="2026-10-08T17:53:20",
          next_run="2026-10-08T21:53:20", updated="2026-10-08T17:53:19"), []),
    (dict(last_run="'not-a-date'", last_attempt="'not-a-date'",
          next_run="'not-a-date'", updated="'not-a-date'"), []),
    # One unorderable field does not excuse the others: the rule is per field. Here
    # the fifth field is the undecided one — the worktree carries no `updated:` line
    # at all, the shape of a task file written before `updated` was a stamp.
    (dict(last_run="2026-10-08T17:53:20", last_attempt=f"'{T1}'",
          next_run=f"'{T1_NEXT}'", updated=None), ["last_attempt", "next_run"]),
    # #3146: `updated` alone beat HEAD's, the other three byte-equal. It is kept on
    # its own, which is the whole of the item — a refused land must not restore a
    # stale age witness onto a run that already stamped it.
    (dict(last_run=f"'{T0}'", last_attempt=f"'{T0}'", next_run=f"'{T0}'",
          updated=f"'{T1_UPDATED}'"), ["updated"]),
], ids=["all-older", "all-equal", "naive-beside-aware", "unparseable",
        "per-field-not-all-or-nothing", "only-updated-advanced"])
def test_a_stamp_that_cannot_be_proved_newer_stays_at_head(vault, stamps, kept):
    """Clause 2 (#2437) and clause 3 (#3146): no proof, no preservation, no raise.

    The five cases that keep nothing put the file back byte for byte — `updated`
    undecidable in each of its five shapes (older, byte-equal, naive beside HEAD's
    offset-bearing one, unparseable, absent from the worktree) stays at HEAD's. The
    per-field case keeps the two stamps it can order and `last_run` still says T0,
    and the last case keeps `updated` alone.
    """
    head_bytes = _commit_task_at_head(vault, TASK_T0)
    (vault / "autonomy/1-task.md").write_text(
        _task_file(stamps["last_run"], stamps["last_attempt"], stamps["next_run"],
                   stamps["updated"]),
        encoding="utf-8")
    _broken_backlog(vault)
    _refused_land(["autonomy/1-task.md", "backlog/9-item.md"])

    after = (vault / "autonomy/1-task.md").read_text(encoding="utf-8")
    if not kept:
        assert after == head_bytes, (
            "an unprovable stamp must leave HEAD's bytes untouched, and did not")
        return
    head_lines, after_lines = head_bytes.splitlines(), after.splitlines()
    changed = {line.split(":")[0]: line
               for line in (b for a, b in zip(head_lines, after_lines) if a != b)}
    assert sorted(changed) == sorted(kept), changed
    assert [line for line in after_lines if line.startswith("last_run:")][0] == \
        f"last_run: '{T0}'", "the naive stamp was kept without proof"


def test_an_updated_line_head_never_held_is_not_invented_by_the_revert(vault):
    """Clause 3's other one-sided shape, for #3146's field specifically.

    HEAD's task file predates `updated` — `last_run`/`last_attempt`/`next_run` only,
    the shape 3 of the 49 live task files is in — while the worktree's completion
    wrote one. A missing HEAD instant is no order, so `updated` is unproved and stays
    absent; and even under a proof, `_restore_run_stamps` will not splice a line into
    front matter that never held the field. The three proved stamps still come back,
    and the revert raises nothing.
    """
    head = ("---\nid: 1\nstatus: up_next\n"
            f"last_run: '{T0}'\nlast_attempt: '{T0}'\nnext_run: '{T0}'\n"
            "---\n# task\n")
    head_bytes = _commit_task_at_head(vault, head)
    (vault / "autonomy/1-task.md").write_text(
        _task_file(f"'{T1}'", f"'{T1}'", f"'{T1_NEXT}'", f"'{T1_UPDATED}'"),
        encoding="utf-8")
    _broken_backlog(vault)
    row = _refused_land(["autonomy/1-task.md", "backlog/9-item.md"])

    after = (vault / "autonomy/1-task.md").read_text(encoding="utf-8")
    after_lines = after.splitlines()
    assert len(after_lines) == len(head_bytes.splitlines()), (
        "keeping an `updated` HEAD never held would add a line the round did not "
        f"write: {after!r}")
    assert not any(l.startswith("updated:") for l in after_lines), after
    assert f"last_run: '{T1}'" in after, (
        "the three proved stamps still have to come back beside it")
    assert row["ok"] is False and row["reverted"][0].startswith("autonomy/1-task.md"), (
        "the row names the three it kept, and only those three: "
        f"{row['reverted']}")


def test_the_reverted_file_is_the_age_witness_the_scheduler_then_reads(vault,
                                                                        monkeypatch):
    """The boundary this item exists for: the revert on one side, `app.autonomy` on the other.

    `revert_paths` writes a file; `app/autonomy.py:117` and `app/autonomy.py:4534`
    read it, and both read `updated` as the age of a run. HEAD holds a task at
    `status: in_progress` whose `updated` is 10 days old — the shape a run's own
    pre-flight commit leaves in the vault — and the worktree holds the same status
    with `updated` one hour old, the dispatch stamp of a run that is going right
    now. `timeout_seconds: 7200` is the window both readers compare that age to.
    After the refusal the recovery pass must find nothing stuck, because the file it
    reads carries the hour-old stamp. With three preserved fields it read HEAD's
    10-day-old one, called a live run stuck, pushed it to `up_next`, and the guard
    at `:4534` — which reads `updated` and nothing else — stopped refusing a second
    run of it. That is the #38 interleaving.
    """
    import datetime

    from app import autonomy

    now = datetime.datetime.now(datetime.timezone.utc)
    stale = (now - datetime.timedelta(days=10)).isoformat()
    live = (now - datetime.timedelta(hours=1)).isoformat()

    def _copy(stamp: str, body: str) -> str:
        """The live task's shape: dispatch fields untouched, only stamps and body move.

        Built here rather than with `_task_file` because that helper writes
        `status: up_next`, and a moved `status` would be a second, unrelated refusal
        reason — this node wants the refusal to come from the broken backlog alone.
        """
        return ("---\nid: 1\nname: task\nstatus: in_progress\ntimeout_seconds: 7200\n"
                f"last_run: '{stamp}'\nlast_attempt: '{stamp}'\n"
                f"next_run: '{stamp}'\nupdated: '{stamp}'\n---\n" + body + "\n")

    _commit_task_at_head(vault, _copy(stale, "# task"))
    (vault / "autonomy/1-task.md").write_text(
        _copy(live, "# task, edited by the round"), encoding="utf-8")
    _broken_backlog(vault)
    monkeypatch.setattr(autonomy, "AUTONOMY_DIR", vault / "autonomy")

    assert _refused_land(["autonomy/1-task.md", "backlog/9-item.md"])["ok"] is False
    assert autonomy.recover_stuck_tasks() == [], (
        "#3146: the reverted file gave `app/autonomy.py:117` HEAD's stale `updated`, "
        "so a run that is still going read as stuck and was pushed to `up_next`")
    assert "status: in_progress" in (vault / "autonomy/1-task.md").read_text(
        encoding="utf-8"), "a recovery that fired would have rewritten the status"

    # The other consumer, `run_task`'s `in_progress` guard at `:4534`, reads the
    # same field through the same parser: the age it computes has to sit inside the
    # task's own window, which is what keeps refusing the second run.
    fm = V._front_matter_map((vault / "autonomy/1-task.md").read_text(encoding="utf-8"))
    updated = autonomy._parse_iso(fm.get("updated"))
    age = (now - updated).total_seconds()
    assert updated is not None and age < int(fm["timeout_seconds"]), (
        f"`:4534` would stop refusing a second run off this file: age={age:.0f}s")


def test_a_path_that_preserves_nothing_reverts_exactly_as_today(vault):
    """Clause 3 (#2437): no stamps involved means today's behaviour, byte for byte.

    Three paths in one refused land: a tracked task with none of the four
    fields, the file whose broken front matter caused the refusal, and a file the
    round created. The first is HEAD's again, the third is gone, and every
    `reverted` entry is the bare path — the shape
    `test_broken_front_matter_is_refused_and_the_file_put_back` asserts.
    """
    head_bytes = git(vault, "show", "HEAD:autonomy/1-task.md").stdout
    (vault / "autonomy/1-task.md").write_text("---\nid: 1\nstatus: up_next\n---\n"
                                              "# task, edited by the round\n",
                                              encoding="utf-8")
    (vault / "autonomy/3-new.md").write_text("---\nid: 3\nstatus: draft\n---\n"
                                             "# new\n", encoding="utf-8")
    _broken_backlog(vault)
    row = _refused_land(["autonomy/1-task.md", "backlog/9-item.md",
                         "autonomy/3-new.md"])

    assert (vault / "autonomy/1-task.md").read_text(encoding="utf-8") == head_bytes
    assert not (vault / "autonomy/3-new.md").exists(), "a created file must go"
    assert row["reverted"] == ["autonomy/1-task.md", "backlog/9-item.md",
                               "autonomy/3-new.md"], row["reverted"]


def test_the_refusal_row_names_the_path_and_every_stamp_it_kept(vault):
    """Clause 4 (#2437/#3146): the ledger says what survived, not only what went.

    One path kept four stamps, one kept nothing: the first appears naming the
    path, each field and the value kept — `updated=<value>` among them, because a
    row that named only three would describe a tree the reader cannot reproduce —
    the second as the bare path, so the row that records a refusal can be read
    without diffing the vault afterwards.
    """
    _commit_task_at_head(vault, TASK_T0)
    (vault / "autonomy/1-task.md").write_text(
        _task_file(f"'{T1}'", f"'{T1}'", f"'{T1_NEXT}'", f"'{T1_UPDATED}'"),
        encoding="utf-8")
    _broken_backlog(vault)
    row = _refused_land(["autonomy/1-task.md", "backlog/9-item.md"])

    assert row["ok"] is False and len(row["reverted"]) == 2, row["reverted"]
    kept, bare = row["reverted"]
    assert kept.startswith("autonomy/1-task.md"), kept
    assert f"last_run={T1}" in kept, kept
    assert f"last_attempt={T1}" in kept, kept
    assert f"next_run={T1_NEXT}" in kept, kept
    assert f"updated={T1_UPDATED}" in kept, kept
    assert bare == "backlog/9-item.md", bare


def test_the_head_checkout_lives_only_in_the_stamp_preserving_helper():
    """Item check (4), as a node: one checkout on this route, and it is the helper's.

    The grep `git grep -n 'checkout", "HEAD"' -- scripts/automod/vault_round.py`
    used to land on a bare checkout inside `revert_paths`, which is how a
    concurrent writer's stamps went out with the round's edit. Read as a count and
    a home, the same fact survives a re-indent that would fool a line-number
    citation.
    """
    src = (Path(__file__).resolve().parent.parent / "scripts" / "automod"
           / "vault_round.py").read_text(encoding="utf-8")
    helper = src.split("def _revert_tracked_path", 1)[1].split("\ndef ", 1)[0]
    caller = src.split("def revert_paths", 1)[1].split("\ndef ", 1)[0]
    assert src.count('"checkout", "HEAD"') == 1, (
        "exactly one path revert on this route, so exactly one place can lose a stamp")
    assert '_git("checkout", "HEAD", "--", p)' in helper, \
        "the checkout is not the helper's"
    assert "_revert_tracked_path(p)" in caller, (
        "revert_paths no longer routes a tracked path through the helper, so the "
        "preservation it performs is unreachable from a refused land")
    assert '"checkout"' not in caller, (
        "revert_paths checking out a path itself is the shape that dropped the stamps")


# @@ autocode round SM_20261008_212442 (#2442): a clause answered over two subjects @@

#: Item #2434's contract, in the shape that made it unlandable: clause 5 is
#: conjunctive over TWO files and `paths` names both.
TWO_FILE_CLAUSES = [
    "The consolidation runbook names the measured tally.",
    "The management runbook names the measured tally.",
    "Neither runbook says `exit 1 when M > 0`.",
    "Both runbooks cite the same audit command.",
    "The tally appears as a mandated report figure in both files — consolidation's "
    "Phase 5.2 report-key block and management's \"Reported in every run's summary "
    "(Stage 6)\" block — skills/nightly-skill-consolidation/SKILL.md and "
    "skills/nightly-skills-management/SKILL.md",
]

CONSOLIDATION = "skills/nightly-skill-consolidation/SKILL.md"
MANAGEMENT = "skills/nightly-skills-management/SKILL.md"


def _twice_answered(slice_: list[int]) -> dict:
    """One `run_grader` answer for `slice_`, with clause 5 graded over BOTH subjects.

    Clause 5's two rows are what a conjunctive clause produces: the grader reads one
    file, says what satisfies the clause there, then reads the other and says the same
    again — each row citing its own file, because `met` needs an evidence path.
    """
    rows = []
    for i in slice_:
        if i == 5:
            rows.append({"clause": 5, "verdict": "met", "evidence_path": CONSOLIDATION,
                         "evidence_line": 1, "test_node_id": "", "how_verified": "read",
                         "note": "the consolidation report-key block carries the figure"})
            rows.append({"clause": 5, "verdict": "met", "evidence_path": MANAGEMENT,
                         "evidence_line": 1, "test_node_id": "", "how_verified": "read",
                         "note": "the management Stage 6 block carries it too"})
        else:
            rows.append({"clause": i, "verdict": "met", "evidence_path": CONSOLIDATION,
                         "evidence_line": 1, "test_node_id": "", "how_verified": "read",
                         "note": f"read for clause {i}"})
    return {"ok": True, "structured": {
        "premise": "sound", "summary": "both runbooks read", "test_honesty": [],
        "seams_unverified": [], "clauses": rows}}


def _two_path_asked(prompt: str) -> list[int]:
    """Which of THIS contract's clauses one grading prompt asks, read off the prompt.

    `_five_clause_asked` matches the module's own `FIVE` text, so it returns [] for a
    different contract and every call would look like it answered nothing.
    """
    return [i for i, t in enumerate(TWO_FILE_CLAUSES, 1) if f"{i}. {t}" in prompt]


#: The marker line these nodes land in both runbooks: the figure clause 5 is about, in
#: the shape the ledger cites. It is the only part of the body these nodes vary.
TALLY_MARKER = ("candidate_body_scoping: whole_file 0 dead_strip 0 input_lost 0\n")


def _runbook_text(path: str) -> str:
    """Plausible SKILL.md text for `path`: the live skill's own front matter, marker line.

    Not cosmetic. Since #2812 the activation corpus covers
    `skills/nightly-skills-management/SKILL.md`, so landing that path is an
    activation-scored landing: `V.land` scores the candidate against the corpus and
    refuses it under the skill's `recall_floor`. A body whose front matter says
    `name: x` scores recall 0.0 and is refused for a reason that has nothing to do with
    the clause ledger these two nodes grade — and a `0.0` score is the #79 shape the
    corpus's own header says must never be the answer. The description is read from the
    loader rather than copied here, because it is the discriminating half and copied it
    would rot the day that runbook's front matter is rewritten.
    """
    from agent_mcp.skills import _iter_skills

    slug = Path(path).parent.name
    live = next((s for s in _iter_skills() if s["name"] == slug), None)
    assert live is not None, (
        f"{slug} is not loader-visible, so its front matter cannot be reproduced for a "
        f"landing that the activation rail will score")
    front = yaml.safe_dump({"name": slug, "description": live["description"]},
                           sort_keys=False, allow_unicode=True)
    return f"---\n{front}---\n{TALLY_MARKER}"


def _run_a_two_path_land(vault, items, monkeypatch, item_id: int):
    """Land #2434's shape once: two paths, five clauses, clause 5 answered twice."""
    write_item(items, item_id, TWO_FILE_CLAUSES)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    for path in (CONSOLIDATION, MANAGEMENT):
        (vault / path).parent.mkdir(parents=True, exist_ok=True)
        (vault / path).write_text(_runbook_text(path), encoding="utf-8")

    def answer(**kw):
        return _twice_answered(_two_path_asked(kw["prompt"]))
    monkeypatch.setattr(RV, "run_grader", answer)
    out = V.land([CONSOLIDATION, MANAGEMENT], "skill: both runbooks report the tally",
                 item_id=item_id)
    return out, _rows("vault_review", item_id), _rows("vault_land", item_id)


def test_a_two_path_vault_land_whose_clause_spans_both_files_commits(vault, items,
                                                                    monkeypatch):
    """Clause 4: the contract that wrote `kind: incomplete` now writes `ok: true`.

    #2434's two `vault_land` rows said `ok: false`, `errors: ["vault review:
    incomplete"]`, `reverted: [both runbooks]`, and the review rows beside them said
    `kind: incomplete`, `review_grader_failed: true`, `clauses: []` — so the item was
    left `draft` with `owed: true` while its five clauses were satisfied in a patch
    file. The same contract, the same two paths and the same twice-answered clause 5
    must now COMMIT: `ok: true`, a non-empty `review_clauses` with one row per clause,
    no `reverted` list, and one review row that is not a grader failure.
    """
    out, reviews, lands = _run_a_two_path_land(vault, items, monkeypatch, 641)
    assert out["review"] == "pass", out
    assert len(lands) == 1 and lands[0]["ok"] is True, lands
    assert not lands[0].get("reverted"), f"a verified edit was reverted: {lands[0]}"
    assert [c["clause"] for c in lands[0]["review_clauses"]] == [1, 2, 3, 4, 5], lands[0]
    assert len(reviews) == 1 and reviews[0]["kind"] == "pass", reviews
    assert not reviews[0].get("review_grader_failed"), reviews[0]
    assert reviews[0]["blocking"] is False, reviews[0]
    assert (vault / CONSOLIDATION).exists() and (vault / MANAGEMENT).exists()


def test_a_merged_clause_puts_its_per_subject_answers_in_the_ledger_row(vault, items,
                                                                        monkeypatch):
    """Clause 3: the AND is visible, so `clause 5 met` says what it actually means.

    The merged verdict alone would read exactly like a clause with one subject, and the
    reason #2434's clause 5 was worth grading twice is precisely that it has two. So
    both the `vault_review` row and the `vault_land` row carry `sub_verdicts` for that
    index — each with its own verdict, evidence path and note — and every other clause
    in the same row has no such key, because it was answered once.
    """
    _, reviews, lands = _run_a_two_path_land(vault, items, monkeypatch, 642)
    for row, label in ((reviews[0], "vault_review"), (lands[0], "vault_land")):
        clauses = row["clauses"] if label == "vault_review" else row["review_clauses"]
        five = next(c for c in clauses if c["clause"] == 5)
        assert five["verdict"] == "met", (label, five)
        subs = five["sub_verdicts"]
        assert [s["verdict"] for s in subs] == ["met", "met"], (label, subs)
        assert [s["evidence_path"] for s in subs] == [CONSOLIDATION, MANAGEMENT], (label, subs)
        assert all(s.get("note") for s in subs), (label, subs)
        singles = [c for c in clauses if c["clause"] != 5]
        assert all("sub_verdicts" not in c for c in singles), (label, singles)


# ── #2459: the grader-failure row carries the failing generation's token counts ──
#
# Three rows on 2026-10-08/09 (item 2411 at 14:05:54Z and 15:03:15Z, item 2453 at
# 2026-10-09T03:24:16Z) read `generation diverged at 8192 tokens` and carry no token
# field of any kind, so nothing can tell the uncapped grammar apart from the #1431
# reasoning tax. `run_grader`'s report already had the numbers — the backend puts
# `finalizer_output_tokens` and `finalizer_reasoning_tokens` on the `done` frame —
# and `grade_vault` dropped them. These nodes pin the row that gets written.

#: The one vault write these four nodes land: a skill file, the same shape the
#: `#2263` diverged-row tests use, so nothing here depends on a bench or memory file.
SKILL_PATHS = ["skills/foo/SKILL.md"]
SKILL_MESSAGE = "skill: foo (#2459)"
#: EDITED_SKILL, not COMMITTED_SKILL: the vault fixture commits the latter, and a
#: landing whose content already sits at HEAD is refused on the "nothing to commit"
#: rail before the row is ever written.
SKILL_BODY = EDITED_SKILL
def test_a_row_recording_a_grader_failure_carries_the_failing_generations_counts(
        vault, items, monkeypatch):
    """#2459 clause 2: the counts reach BOTH rows, read out of the ledger.

    Attempt 1 writes `vault_review` and nothing else; attempt 2 writes the paired
    `vault_land ok: false` row. Both have to carry `output_tokens` and
    `reasoning_tokens`, and they have to be the same pair — a row that recorded the
    review's counts and a land row that recorded a different generation's would be
    two numbers nobody can compare. Read from the ledger, because the agent is
    handed `json.dumps(out)`, so an in-process value can still be dropped before the
    row is written.
    """
    import scripts.automod.review as RV
    _write_six_clause_item(items)
    calls = {"n": 0}

    def grader(**kw):
        calls["n"] += 1
        return (RV.GRADER_DIVERGED, DIVERGED_2260, [],
                {"output_tokens": 8192, "reasoning_tokens": 6117})

    (vault / "skills" / "foo" / "SKILL.md").write_text(SKILL_BODY)
    monkeypatch.setattr(V, "GRADER", grader)
    for _ in (1, 2):
        with pytest.raises(V.VaultRoundError):
            V.land(SKILL_PATHS, SKILL_MESSAGE, item_id=610)
    assert calls["n"] == 2, "attempt 1 burns its attempt and re-offers; attempt 2 blocks"

    rev = _rows("vault_review", 610)[-1]
    assert rev["kind"] == RV.GRADER_DIVERGED, rev["kind"]
    assert rev["output_tokens"] == 8192, rev
    assert rev["reasoning_tokens"] == 6117, rev

    land = next(r for r in _rows("vault_land", 610) if r["ok"] is False)
    assert land["output_tokens"] == rev["output_tokens"], land
    assert land["reasoning_tokens"] == rev["reasoning_tokens"], land


def test_the_counts_on_the_row_are_the_failing_generation_not_a_sum_over_the_shrink(
        vault, items, monkeypatch):
    """#2459 clause 3, end to end: two re-asks, and the row names the one that failed.

    `V.GRADER` is the real `review.grade_vault` and only `RV.run_grader` is replaced,
    so the shrink in `grade_vault` runs for real over the item's own contract: the
    planned call is refused at 8192 tokens, #2341 re-asks a smaller chunk, that
    diverges at 311. The row answers one question — was a generation's budget the
    problem — so it carries 311, the generation whose error text is in
    `review_reason`, and a row reading 8503 would describe a budget the model was
    never given. `review.GEN` is untouched: what reaches the ledger is the same text
    the rail already wrote.
    """
    import scripts.automod.review as RV
    _write_six_clause_item(items)
    S.append_event({"event": "backlog_triage", "item_id": 610, "verdict": "confirmed",
                    "surface": "vault", "check": "pytest tests/ -k vault_round",
                    "evidence": "the grader-failure ledger row carries no token field",
                    "premise_check": "read the three `kind: diverged` rows",
                    "acceptance": "the row carries the failing generation's counts",
                    "clauses": list(SIX)}, path=S.LEDGER_PATH)
    state = {"i": 0}
    counts = [(8192, 6117), (311, 44)]

    def run_grader(**kw):
        i = min(state["i"], len(counts) - 1)
        state["i"] += 1
        out, reason = counts[i]
        why = f"finalizer failed: generation diverged at {out} tokens"
        return {"ok": False, "error": why, "structured": None, "structured_error": why,
                "finalizer_output_tokens": out, "finalizer_reasoning_tokens": reason}

    (vault / "skills" / "foo" / "SKILL.md").write_text(SKILL_BODY)
    monkeypatch.setattr(RV, "run_grader", run_grader)
    monkeypatch.setattr(V, "GRADER", RV.grade_vault)
    _real_vr = V._vault_review

    def _probe(*a, **k):
        import traceback
        try:
            return _real_vr(*a, **k)
        except BaseException:
            traceback.print_exc()
            raise
    monkeypatch.setattr(V, "_vault_review", _probe)
    with pytest.raises(V.VaultRoundError):
        V.land(SKILL_PATHS, SKILL_MESSAGE, item_id=610)

    rows = _rows("vault_review", 610)
    assert rows[-1]["kind"] == RV.GRADER_DIVERGED, rows[-1]["kind"]
    assert "generation diverged at 311 tokens" in rows[-1]["review_reason"], rows[-1]
    assert state["i"] > 1, "the shrink has to have re-asked, or this tests nothing"
    assert rows[-1]["output_tokens"] == 311, rows[-1]
    assert rows[-1]["reasoning_tokens"] == 44, rows[-1]
    assert rows[-1]["output_tokens"] != sum(c[0] for c in counts[:state["i"]]), (
        "a sum across the re-asks is not the budget of any one generation")


@pytest.mark.parametrize("usage", [{}, {"output_tokens": None, "reasoning_tokens": None},
                                   {"output_tokens": 8192}])
def test_a_grader_failure_row_written_without_usage_omits_the_keys_and_raises_nothing(
        vault, items, monkeypatch, usage):
    """#2459 clause 4: no counts is not an error, and it is not a zero either.

    Three shapes the field genuinely takes: no `usage_out` at all (a `run_finalizer`
    -shaped fake, or a grader that never got a `done` frame because the transport
    failed or the read timed out); a usage dict whose values are None, which is what
    `report.get(key)` yields when the key is absent from the frame; and a
    half-populated dict. The failure still blocks and is still recorded, and the row
    simply has no token field — `append_event` would happily persist a `None`, and a
    `None` in a count column is what makes a later mean silently wrong.
    """
    import scripts.automod.review as RV
    _write_six_clause_item(items)
    (vault / "skills" / "foo" / "SKILL.md").write_text(SKILL_BODY)
    monkeypatch.setattr(V, "GRADER",
                        lambda **kw: (RV.GRADER_DIVERGED, DIVERGED_2260, [], usage))
    with pytest.raises(V.VaultRoundError):
        V.land(SKILL_PATHS, SKILL_MESSAGE, item_id=610)

    rev = _rows("vault_review", 610)[-1]
    assert rev["kind"] == RV.GRADER_DIVERGED and rev["blocking"] is True, rev
    assert "output_tokens" not in rev, rev
    assert "reasoning_tokens" not in rev, rev


def test_a_passing_vault_review_row_still_carries_no_token_field(vault, items,
                                                                 monkeypatch):
    """The 392 rows that already exist keep their shape.

    #2459 exists because a failure row cannot be attributed. A completed grading's
    token spend is not the missing measurement, and stamping it on every landing
    would change the shape of the passing rows for a question nobody is asking — so
    the success path writes exactly what it wrote before, with no token key.
    """
    clauses = [{"n": i + 1, "verdict": "met", "how_verified": "ran",
                "evidence": "tests/test_automod_vault_round.py::test_ok"} for i in range(6)]
    (vault / "skills" / "foo" / "SKILL.md").write_text(SKILL_BODY)
    monkeypatch.setattr(V, "GRADER",
                        lambda **kw: ("pass", [], clauses,
                                      {"output_tokens": 120, "reasoning_tokens": 90}))
    out = V.land(SKILL_PATHS, SKILL_MESSAGE, item_id=610)
    assert out["ok"] is True, out
    rev = _rows("vault_review", 610)[-1]
    assert rev["kind"] == "pass", rev["kind"]
    assert "output_tokens" not in rev and "reasoning_tokens" not in rev, rev


# ---------------------------------------------------------------------------
# The witness rung on this door (#2520). #2381 put it between staging and
# `git commit` in `scripts/util/vault-commit.sh`, which every nightly writer runs, and
# this landing door committed through without it — while this door is the busier of
# the two: 59 `ok: true` `vault_land` rows in promotions.jsonl since 2026-10-08, 33 of
# them staging `skills/` or `knowledge/`, and the one witnessed skill on this box came
# through here seven times `ok: true` with no witness key on any row. The row that
# proves it is vault `5c6793be` (item #2425, 2026-10-08T17:24:20Z), after which the
# fixture sat at 17,272 B / 74 against a live 18,554 B / 76 and the next morning's
# marked `live_vault` node went red as #2468.
# ---------------------------------------------------------------------------

#: The staged path and the fixture spelling from the incident, kept as the real pair
#: (`-` -> `_`, extension dropped) because the normalization is the whole matcher.
WITNESSED = "skills/foo/step-2a-ter-curation.md"
WITNESS_FIXTURE = "step_2a_ter_curation_witness_2212.md"

#: Staged deliberately at a different size than the fixture: the finding's job is to
#: report the two counts so a reader can see how far apart they are without `wc`, and
#: staging a copy of the fixture would show only one number twice.
WITNESS_STAGED = "# §2a-ter curation\n\n- a bullet this land appended\n"
WITNESS_COPY = "# §2a-ter curation\n\n- the copy #2284 reviewed\n" * 4


def _witness_corpus(tmp_path, monkeypatch, *, lookalikes: dict[str, str] | None = None):
    """A tmp `tests/fixtures` holding the one witness fixture the rung should find.

    A tmp corpus, not this checkout's, for two reasons: `FIXTURES_DIR` is
    module-derived, so a node reading the real corpus goes red the day a second
    witness is frozen; and every byte figure asserted below is measured from a file
    this helper wrote, so a number that moved here is a number this file moved. The
    name is still a `*_witness_*.md` spelling — the corpus rule is exercised, not
    bypassed — and `lookalikes` is where a node puts a name that must NOT match.
    """
    from scripts.util import witness_fixture_findings as WIT
    corpus = tmp_path / "fixtures"
    corpus.mkdir(parents=True, exist_ok=True)
    (corpus / WITNESS_FIXTURE).write_text(WITNESS_COPY, encoding="utf-8")
    for name, text in (lookalikes or {}).items():
        (corpus / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(WIT, "FIXTURES_DIR", corpus)
    return corpus


def _figures(data: bytes) -> tuple[int, int]:
    """(bytes, newlines) measured here, the independent measurement the warning's
    two numbers are checked against rather than the rung's own `counts_of`."""
    return len(data), data.count(b"\n")


def test_a_land_staging_a_witnessed_skill_reports_the_finding_and_still_commits(vault,
                                                                               tmp_path,
                                                                               monkeypatch):
    """Clause 1: the finding is on `land()`'s dict AND the ledger row, byte counts
    and all, and the commit happened exactly as it would have without the rung.

    The two surfaces are asserted separately on purpose. The row is the only durable
    copy — this door prints nothing, and `memory/audit/writes.jsonl` belongs to
    `agent_mcp/vault.py`, not to `vault_round.py` — so #2425's silent landing is
    findable only here; the dict is what the agent reads in the turn that caused the
    drift, which is the only moment the draft can be filed with the counts still in
    context. Both sides' figures are re-measured from disk rather than asked of
    `counts_of`, and the advice tail is asserted because a row that says only
    "drifted" cannot be triaged from the log that carries it.
    """
    corpus = _witness_corpus(tmp_path, monkeypatch)
    fixture = corpus / WITNESS_FIXTURE
    (vault / "skills" / "foo" / "step-2a-ter-curation.md").write_text(WITNESS_STAGED,
                                                                     encoding="utf-8")
    fb, fn = _figures(fixture.read_bytes())
    sb, sn = _figures((vault / WITNESSED).read_bytes())

    out = V.land([WITNESSED], "curation: appended a bullet")

    assert out["ok"] is True, f"a report-only finding refused the land: {out}"
    assert WITNESSED in git(vault, "show", "--format=", "--name-only",
                            out["commit"]).stdout, "the witnessed path did not land"
    findings = out["witness_findings"]
    assert isinstance(findings, list) and len(findings) == 1, findings
    line = findings[0]
    assert WITNESS_FIXTURE in line and WITNESSED in line, line
    assert f"fixture {fb} B / {fn} newlines" in line, line
    assert f"staged {sb} B / {sn} newlines" in line, line
    assert "backlog draft" in line, f"the advice tail is gone: {line}"
    ev = _events("vault_land")[-1]
    assert ev["ok"] is True and ev["witness_findings"] == findings, ev


def test_a_land_matching_no_fixture_carries_no_witness_key_on_either_surface(vault,
                                                                            tmp_path,
                                                                            monkeypatch):
    """Clause 3: silence means the KEY IS ABSENT, on a corpus that could have fired.

    Three things make the zero answer mean something. The corpus is listed by the
    matcher first, so a zero cannot be an unreadable directory — the same control
    `tests/test_vault_commit_witness_warning.py::
    test_the_matcher_reports_no_hit_for_a_stem_no_fixture_name_contains` has to carry,
    because `witness_fixtures` answers `[]` for both cases. The land stages two paths,
    one of them a `memory/` note whose basename is the witnessed file's: one path in
    the whole vault has a fixture, so a key on every row would be an alarm inside a
    week, and a row shaped as it was before this key existed is what lets its presence
    be the whole answer to "did that land stage a witnessed file?". The last assertion
    greps the whole row rather than one key, because a key named elsewhere — a second
    matcher, an empty list written unconditionally — would otherwise read as silence.
    """
    import json

    from scripts.util import witness_fixture_findings as WIT
    corpus = _witness_corpus(tmp_path, monkeypatch)
    assert [fx.name for _p, fx in WIT.witness_matches([WITNESSED], corpus)] == \
        [WITNESS_FIXTURE], "the corpus is not answering, so the zero below proves nothing"

    (vault / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n# foo v2\n")
    (vault / "memory").mkdir()
    (vault / "memory" / "step-2a-ter-curation.md").write_text(
        "# a memory note that shares the stem\n", encoding="utf-8")

    out = V.land(["skills/foo/SKILL.md", "memory/step-2a-ter-curation.md"],
                 "skill: foo v2, and its note")

    assert out["ok"] is True and len(out["paths"]) == 2, out
    assert "witness_findings" not in out, out
    ev = _events("vault_land")[-1]
    assert "witness_findings" not in ev, ev
    assert "witness" not in json.dumps(ev).lower(), ev


async def test_the_witness_finding_survives_the_mcp_tool_boundary(vault, tmp_path,
                                                                  monkeypatch):
    """The process boundary the rung's text has to cross to be worth writing.

    `agent_mcp/automod.py:958` calls `VR.land(...)` and hands the agent
    `json.dumps(out)`: the finding is either in that string or it is in a ledger a
    week away, and the writer with the drift in front of it is the one that can act.
    The sibling node above (`test_the_landing_fields_survive_the_mcp_tool_boundary`)
    is the precedent for what counts as crossing this seam — the real handler through
    `AM.call_tool`, with only the IV gate stubbed, because what is under test is the
    payload and not who may call.
    """
    import json

    import agent_mcp.automod as AM
    _witness_corpus(tmp_path, monkeypatch)
    monkeypatch.setattr(AM, "_inner_voice_gate", lambda action: None)
    (vault / "skills" / "foo" / "step-2a-ter-curation.md").write_text(WITNESS_STAGED,
                                                                     encoding="utf-8")

    payload = json.loads((await AM.call_tool("automod_vault_land", {
        "paths": [WITNESSED],
        "message": "curation: appended a bullet"})).content[0].text)

    assert payload["ok"] is True and payload["commit"], payload
    assert payload["witness_findings"], "the finding stopped at the tool boundary"
    # The tmp corpus is outside the checkout, so `_display` answers with an absolute
    # path — the fixture's own name is the part that survives either rendering.
    assert WITNESS_FIXTURE in payload["witness_findings"][0], payload["witness_findings"]
    assert _events("vault_land")[-1]["witness_findings"] == payload["witness_findings"]


# ---------------------------------------------------------------- #2721: the recovery tag
# reaches the row. `grade_vault` marks a rescued grading with `RV.RECOVERY_TAG` as a PREFIX
# of its findings (pinned by tests/test_automod_review_turn_text_recovery.py); `_note_reviewed`
# is what writes those findings into the `vault_review` ledger row, joining them with "; " and
# clipping the whole at 800 characters. A tag that arrived as a SECOND finding would be
# clipped away on a long refusal and the row would read as an ordinary grading again.


def _rescued_findings(indices, *, failed="generation diverged at 8192 tokens", pad=""):
    """The findings string a rescued grading reports, from the real producer.

    Built by `RV.recovered_findings_prefix`, the same call `grade_vault` makes — so the tag
    under test is the shipped one, its real length and spelling, not a string this file
    invents. `pad` is grader prose, to put real pressure on the row's 800-char clip.
    """
    return (RV.recovered_findings_prefix(indices, failed) + pad
            + "; clause 1 is met on the evidence cited")


def test_a_row_scored_from_recovered_turn_text_is_distinguishable_from_one_the_decoder_wrote(
        vault, items, monkeypatch):
    """#2721 clause 5, across `land()` -> `_vault_review` -> the ledger row.

    Two landings of one item, graded by stubs that differ only in whether the verdicts came
    out of a generation's prose: the rescued row's `findings` carries the tag and names both
    the clauses read from turn text and the symptom that forced it; the guided row's carries
    neither. Everything the land decision keys on is IDENTICAL in the two rows — same kind,
    same five `met` clauses, both letting the landing through — which is precisely why the
    findings text has to be the thing that tells them apart.
    """
    write_item(items, 1, [
        "the staged skill file is written",
        "the ledger row carries the provenance tag",
        "the shrink note is kept beside it",
        "the 800-character clip spares the tag",
        "the second landing re-reads the same item",
    ])
    clauses = [{"clause": i, "verdict": "met"} for i in range(1, 6)]
    # `GRADER` answers with the `(kind, findings, clauses)` tuple `grade_vault` returns.
    rescued = ("pass", _rescued_findings([1, 2, 3]), clauses)
    monkeypatch.setattr(V, "GRADER", lambda **kw: rescued)
    (vault / "skills" / "x").mkdir(parents=True)
    (vault / "skills" / "x" / "SKILL.md").write_text("first\n", encoding="utf-8")
    assert V.land(["skills/x/SKILL.md"], "skill: x (#1)", item_id=1)["ok"] is True
    row_rescued = _events("vault_review")[-1]

    monkeypatch.setattr(V, "GRADER", lambda **kw:
                        ("pass", "each clause read off the staged diff", clauses))
    (vault / "skills" / "x" / "SKILL.md").write_text("second\n", encoding="utf-8")
    assert V.land(["skills/x/SKILL.md"], "skill: x again (#1)", item_id=1)["ok"] is True
    row_graded = _events("vault_review")[-1]

    assert RV.RECOVERY_TAG in row_rescued["findings"], row_rescued["findings"]
    assert "clause(s) 1, 2, 3" in row_rescued["findings"], row_rescued["findings"]
    assert "generation diverged at 8192 tokens" in row_rescued["findings"], row_rescued
    assert RV.RECOVERY_TAG not in row_graded["findings"], row_graded["findings"]
    assert row_graded["kind"] == row_rescued["kind"] == "pass", (row_graded, row_rescued)
    assert ([c["verdict"] for c in row_rescued["clauses"]]
            == [c["verdict"] for c in row_graded["clauses"]] == ["met"] * 5)


def test_the_recovery_tag_survives_the_shrink_note_and_the_800_char_clip(vault, items,
                                                                         monkeypatch):
    """A rescued grading that ALSO shrank keeps both notes, and the tag is the one that lasts.

    `_note_reviewed` appends the shrink note to `findings[0]` and clips the join at 800
    characters, so the two notes share one string: the shrink note has survived that clip
    since #2341 by sitting in front, and this puts 400 characters of grader prose in front of
    THAT to show the tag rides along rather than being the first thing cut. A provenance
    marker clipped off a row is a row that claims to be an ordinary grading, which is the
    failure #2720's ledger is evidence of.
    """
    write_item(items, 1, [
        "the staged skill file is written",
        "the ledger row carries the provenance tag",
        "the shrink note is kept beside it",
        "the 800-character clip spares the tag",
        "the second landing re-reads the same item",
    ])
    # The real composition order: `grade_vault` puts the shrink note in FRONT of the
    # failure text and the recovery tag in front of that (pinned in
    # tests/test_automod_review_turn_text_recovery.py), so this is one string, as it is there.
    findings = (RV.recovered_findings_prefix([4, 5], "generation diverged at 8192 tokens")
                + "[clause(s) 4, 5 asked at 2 clauses per call shrank to 1 clause per call] "
                + "clause 5 is unmet: " + "detail " * 60)
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "retry", findings,
        [{"clause": 4, "verdict": "met"}, {"clause": 5, "verdict": "unmet"}]))
    (vault / "skills" / "x").mkdir(parents=True)
    (vault / "skills" / "x" / "SKILL.md").write_text("first\n", encoding="utf-8")
    with pytest.raises(V.VaultRoundError, match="review sent it back"):
        V.land(["skills/x/SKILL.md"], "skill: x (#1)", item_id=1)
    row = _events("vault_review")[-1]
    assert row["kind"] == "retry", row       # `retry`, not a grader failure
    assert RV.RECOVERY_TAG in row["findings"], row["findings"]
    assert "clause(s) 4, 5" in row["findings"], row["findings"]
    assert "shrank to 1 clause per call" in row["findings"], row["findings"]
    assert len(row["findings"]) <= 800, len(row["findings"])


# ===========================================================================
# #3039: a refused land must not delete a backlog item file HEAD never tracked.
#
# `revert_paths` decided that an untracked path is one the round CREATED and
# unlinked it whole. On a vault round the round's own item file is always in that
# path set — the acceptance clauses end with it — so a diverged review deleted the
# very artifact it was grading, and the census text the clauses cited with it.
#
# It fired on the round that filed this item. The 2026-10-19T21:56:56Z
# `vault_land ok=false` row for item 3035 lists 8 reverted paths, among them that
# item's own file and the successor filing the same round had just created. A bare
# path in such a row is not proof of deletion — the tracked branch appends one too —
# so what decides it is the vault history: `git log --follow --name-status --
# 'backlog/3035-*'` holds exactly one entry, `A
# backlog/3035-triage-stranded-merged-finding-blocks-after-the-he.md` at ffbb7139.
# The file was untracked at HEAD when the refusal fired, so the unlink was the only
# branch that could act on it, and the implementer had to retype the item.
#
# The achievable property is "not deleted". Git holds no pre-round copy of a path
# untracked at HEAD and `app/backlog_write.py` keeps no second store — the markdown
# file IS the store — so the bytes that survive are the round's. #2437's reason to
# delete a created file (it goes on arming the task the refusal exists to stop)
# reaches `autonomy/*.md` and stops there: a `backlog/*.md` arms no task and feeds
# no prompt, which is what
# `test_loaders_run_only_for_paths_that_feed_a_prompt_or_the_scheduler` already pins.
# #3272 then removed the `.md` from the KEEP side of that rule, because a promotions
# extract under `backlog/data/` is a `.jsonl` and the refusal unlinked the bytes it had
# been grading: the class argument above holds for it word for word, and the extension
# was never part of the reason.
# ===========================================================================

#: The round's edit to its own item file, in the shape `app/backlog_write.py` writes.
ROUND_ITEM_TEXT = "---\nstatus: up_next\n---\n# item, rewritten by the round\n"

#: A successor item the same round filed: NOT the item the round was opened for.
SUCCESSOR_TEXT = "---\nstatus: draft\n---\n# successor filed by the round\n"

#: A task file the round created, with front matter that parses, so the only thing
#: separating it from the backlog files above is the directory it lives in.
CREATED_TASK_TEXT = (f"---\nid: 1\nstatus: up_next\n---\n\n{CONTRACT}"
                     + "\n\n# task, created by the round\n")


def _untrack_at_head(vault, rel: str) -> None:
    """Drop `rel` from HEAD while leaving its bytes on disk.

    That is the shape every item filed since the vault's last `backlog/` commit is in:
    `app/backlog_write.py` writes the file and stops, so a new item stays untracked
    until some unrelated lane sweeps `backlog/` into a commit.
    """
    git(vault, "rm", "-q", "--cached", "--", rel)
    git(vault, "commit", "-q", "-m", f"fixture: stop tracking {rel}")
    assert git(vault, "cat-file", "-e", f"HEAD:{rel}").returncode != 0, rel


def _broken_created_task(vault, rel: str = "autonomy/2-new.md") -> str:
    """Create a task file whose front matter does not parse, and name it: the refusal.

    The refusal has to come from somewhere other than the paths under test, exactly as
    `_refused_land` arranges it for #2437. Unparseable front matter on a created file is
    also the error `validate()` short-circuits on, so the deeper rails — the loader
    subprocess, the schedule guard — never run in these four nodes.
    """
    (vault / rel).write_text("---\nnot: [valid\n---\n", encoding="utf-8")
    return rel


def _refused_batch(paths, *, item_id=None):
    """Refuse a land over `paths` and hand back its row (see `_refused_land`)."""
    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land(list(paths), "item: the round's edit", item_id=item_id)
    return _events("vault_land")[-1]


def test_a_refused_land_keeps_an_untracked_backlog_item_file(vault):
    """Clause 1: the round's own item file survives the refusal that reverts it.

    `backlog/9-item.md` is untracked at HEAD and carries the round's edit; the land is
    refused for a reason elsewhere in the batch. Afterwards the file is on disk and
    `git status` shows it as `??`. Its bytes are the round's, and that is the whole
    claim: there is no pre-round copy of an untracked path to restore.
    """
    _untrack_at_head(vault, "backlog/9-item.md")
    f = vault / "backlog" / "9-item.md"
    f.write_text(ROUND_ITEM_TEXT, encoding="utf-8")
    row = _refused_batch(["backlog/9-item.md", _broken_created_task(vault)])

    assert f.exists(), (
        f"the refusal deleted the item it was grading: {row['reverted']}")
    assert f.read_text(encoding="utf-8") == ROUND_ITEM_TEXT
    # `-uall` because plain `--short` collapses a directory whose every file is
    # untracked into one `?? backlog/` line, which names the file without proving it.
    assert "?? backlog/9-item.md" in \
        git(vault, "status", "--short", "--untracked-files=all").stdout, (
            "a kept item file is untracked again, not a committed one")


def test_a_refused_land_keeps_a_created_item_that_is_not_the_round_s_own(vault):
    """Clause 2: the keep rule is the path class, not the round's `item_id`.

    One refusal over two backlog paths: the item the round was opened for (9, its file
    untracked and edited) and a successor the round CREATED (10). Both survive. A rule
    keyed to `item_id` would keep 9 and delete 10 — and deleting the successor is what
    actually happened on 2026-10-19, where one refusal took `backlog/3035-*.md` and the
    newly filed `backlog/3036-*.md` together.
    """
    _untrack_at_head(vault, "backlog/9-item.md")
    (vault / "backlog/9-item.md").write_text(ROUND_ITEM_TEXT, encoding="utf-8")
    succ = vault / "backlog" / "10-successor.md"
    succ.write_text(SUCCESSOR_TEXT, encoding="utf-8")
    row = _refused_batch(["backlog/9-item.md", "backlog/10-successor.md",
                          _broken_created_task(vault)], item_id=9)

    assert (vault / "backlog" / "9-item.md").exists(), row["reverted"]
    assert succ.exists(), (
        "the successor filing is not the item the round was opened for, so an "
        f"item_id-keyed keep rule would have deleted it: {row['reverted']}")
    assert succ.read_text(encoding="utf-8") == SUCCESSOR_TEXT


def test_a_refused_land_still_deletes_an_untracked_autonomy_task(vault):
    """#2437's exception survives #3375's widening: a created task file still goes.

    One refusal, two files untracked at HEAD, one of each class: the backlog item stays
    and the autonomy task is gone. #2437's reason stands for the task — a created
    `autonomy/*.md` left in the tree goes on arming the task the refusal exists to stop
    — and nothing under `backlog/` arms anything, so deletion there buys no safety, nor
    since #3272 buys any safety at all: the same refusal unlinked a `.jsonl` witness.

    The rule is now inverted (#3375: keep everything outside `ARMING_PATH_PREFIXES`), so
    what this node pins is the exception rather than the boundary of a carve-out — the
    sentence it used to carry, that the keep rule "covers nothing outside" `backlog/`,
    describes a rule the code no longer has.
    """
    _untrack_at_head(vault, "autonomy/1-task.md")
    _untrack_at_head(vault, "backlog/9-item.md")
    task = vault / "autonomy" / "1-task.md"
    task.write_text(CREATED_TASK_TEXT, encoding="utf-8")
    item = vault / "backlog" / "9-item.md"
    item.write_text(ROUND_ITEM_TEXT, encoding="utf-8")
    row = _refused_batch(["autonomy/1-task.md", "backlog/9-item.md",
                          _broken_created_task(vault)])

    assert not task.exists(), (
        "#2437: a created task file left on disk keeps arming the task this refusal "
        "exists to stop — `autonomy/` is one of the two prefixes whose presence arms "
        "behaviour, so it stays deleted whatever the keep rule covers elsewhere"
    )
    assert item.exists(), row["reverted"]


#: Prose the round CREATED outside `backlog/`. The 2026-10-26T07:59:25Z refusal on item
#: #3366 unlinked exactly this shape — a created `knowledge/` note — and the file exists
#: today only because the nightly knowledge write re-committed it as `d32d8697` fourteen
#: minutes later. Byte-exact bytes matter here: the claim is "the round's copy survives",
#: not "a file with that name exists".
CREATED_NOTE_TEXT = "---\ntype: note\n---\n# a note the round created\n"

#: Classes a refused land now keeps, one refusal each. `knowledge/` is the case #3366
#: lost; the deep one is the shape that case had; `memory/` and `plans/` are two more
#: classes a round actually writes, so the rule cannot quietly become `backlog/` plus
#: `knowledge/` again the way #3039's `.md` quietly became none-of-`backlog/` in #3272.
KEPT_CLASSES = ["knowledge/x.md",
                "knowledge/youtube/AI_Engineer/20261026-note.md",
                "memory/a-note.md",
                "plans/2026-10-26-a-round.md",
                "backlog/10-successor.md"]


def _created_note(vault, rel: str) -> Path:
    """Write `rel` as a created, untracked note and return it."""
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CREATED_NOTE_TEXT, encoding="utf-8")
    return path


def test_a_refused_land_keeps_an_untracked_knowledge_note(vault):
    """#3375 clause 1: prose outside `backlog/` survives the refusal, byte-for-byte.

    `knowledge/x.md` is created by the round and untracked at HEAD; the refusal comes from
    a different path in the batch, so nothing about the note is under grading. After the
    refusal the note is on disk, byte-identical to what the round wrote, still untracked,
    and its `reverted` entry carries the kept marker.

    This is the node that goes red if `revert_paths`'s `unlink()` is restored for a path
    `_kept_when_untracked` does not exempt: the deletion is unrecoverable precisely because
    an untracked path has no HEAD copy, so "left it on disk with the round's bytes" is the
    whole of what a refusal can promise, and 2026-10-26 is the ledger's evidence that the
    old default did not deliver it.
    """
    note = _created_note(vault, "knowledge/x.md")
    before = note.read_bytes()
    row = _refused_batch(["knowledge/x.md", _broken_created_task(vault)])

    assert note.is_file(), (
        "the refusal destroyed a knowledge note it was not grading, which is what it did "
        f"to #3366's note on 2026-10-26T07:59:25Z: {row['reverted']}")
    assert note.read_bytes() == before, (
        "the note survived but not as written: an untracked path has no HEAD copy to "
        "restore, so the only bytes a refusal can leave are the round's")
    assert "?? knowledge/x.md" in git(
        vault, "status", "--short", "--untracked-files=all").stdout, (
        "a kept note is untracked again, not silently committed by the refusal")
    kept = [e for e in row["reverted"] if e.startswith("knowledge/x.md")]
    assert kept == ["knowledge/x.md" + V.KEPT_UNTRACKED_NOTE], (
        f"the row does not say it kept the note: {row['reverted']}")


def test_a_refused_land_still_deletes_every_path_whose_presence_arms_something(vault):
    """#3375 clause 2: the exception is behaviour-bearing, and only that.

    One refusal, four untracked created files: a task, a `SKILL.md` in a brand-new skill
    directory, a knowledge note, and the file that caused the refusal. The task and the
    skill are gone and recorded as bare paths; the note is kept.

    The skill half is why the exception could not stay `autonomy/`-only as this item first
    framed it: `agent_mcp/skills.py:240-249` yields a directory to the index as soon as its
    `SKILL.md` exists on disk, `app/uptake.py:1736` counts the same way, and
    `skill_activation_findings` is a land-door rail `validate()` refuses on — so a kept
    refused skill would sit in the index and in every prompt's skill list, and the refusal
    would have undone itself. The 2026-10-18T15:00:20Z ledger row is this same pair
    (`skills/find-all-arms-run/SKILL.md` with `autonomy/102-find-all-arms-run.md`), which is
    also why the deletion is not hypothetical for skills.
    """
    _untrack_at_head(vault, "autonomy/1-task.md")
    task = vault / "autonomy" / "1-task.md"
    task.write_text(CREATED_TASK_TEXT, encoding="utf-8")
    skill = _created_note(vault, "skills/bar/SKILL.md")
    note = _created_note(vault, "knowledge/x.md")
    row = _refused_batch(["autonomy/1-task.md", "skills/bar/SKILL.md",
                          "knowledge/x.md", _broken_created_task(vault)])

    assert not task.exists(), (
        f"#2437: a created task file left on disk arms the task: {row['reverted']}")
    assert not skill.exists(), (
        "a SKILL.md left on disk arms the skill: the index, the Skills page, the tab count "
        f"and every prompt's skill list read it off presence alone: {row['reverted']}")
    for armed in ("autonomy/1-task.md", "skills/bar/SKILL.md"):
        assert armed in row["reverted"], (
            f"{armed} is not a bare path in the row, so the row misreports a deletion "
            f"that this refusal did perform: {row['reverted']}")
        assert not any(e.startswith(armed) and " kept" in e
                       for e in row["reverted"]), row["reverted"]
    assert note.exists() and note.read_text(encoding="utf-8") == CREATED_NOTE_TEXT, (
        "the two arming prefixes went and took the note with it, which is the old default "
        f"back again: {row['reverted']}")


@pytest.mark.parametrize("rel", KEPT_CLASSES,
                         ids=[Path(rel).parent.name for rel in KEPT_CLASSES])
def test_every_kept_path_is_annotated_and_the_marker_names_no_directory(vault, rel):
    """#3375 clause 3: the marker describes any kept class, and no kept path is bare.

    Two halves, one per risk. The parametrised half runs the whole kept-class list through
    a real refusal, because the failure this file has already lived twice is a rule written
    for one directory and inherited by the next: #3039 wrote `backlog/*.md`, #3272 found it
    had silently excluded `.jsonl`, and #3375 found the same shape one directory up. The
    wording half asserts the marker itself says nothing about a directory — "untracked
    backlog file" was true of the old rule and would have booked #3366's note onto the
    ledger row as a backlog file.
    """
    note = _created_note(vault, rel)
    row = _refused_batch([rel, _broken_created_task(vault)])

    assert note.is_file(), f"a refusal deleted a created {rel}"
    assert row["reverted"][0] == rel + V.KEPT_UNTRACKED_NOTE, (
        f"{rel} is not annotated as kept: {row['reverted']}")
    marker = V.KEPT_UNTRACKED_NOTE
    assert "backlog" not in marker.lower(), (
        f"the kept marker still names one directory: {marker!r}")
    assert "/" not in marker, (
        f"the marker names a path class, which the kept class is no longer: {marker!r}")
    for phrase in ("kept", "untracked", "left on disk", "no pre-round copy"):
        assert phrase in marker, (
            f"the marker lost {phrase!r}, and with it the fact that a kept path is the "
            f"round's bytes rather than HEAD's: {marker!r}")


# ── #3272: a witness-glob path is a landable file, not a permanently refused one ──
#
# `tests/test_failure_ledger_witness.py::test_every_dated_promotions_extract_is_committed_and_parses`
# asked every dated promotions extract on disk whether the vault's index already held it.
# Asked of a PRE-commit tree that is not a check, it is a ban: the only tree in which a
# brand-new extract answers "yes" is the commit the land was on its way to make. So the
# probe refused, the refusal called `revert_paths`, and `revert_paths` unlinked the file it
# had just been grading — item #3264's whole deliverable, on 2026-10-24, with no route and
# no re-runnable bytes. The witness node is narrowed in its own file; the two nodes here
# pin what that surface cannot pin for itself: that a land of such a file REACHES a commit,
# and that if a different rail refuses it, the bytes are still there to land again.

#: #3264's real artifact name, kept exact: the node below is worth nothing if the shape
#: it lands is one the witness glob does not match, and the glob is `*.????-*promotions.jsonl`.
PROMOTION_EXTRACT_REL = "backlog/data/2026-10-19.2992-lloyd-automod-promotions.jsonl"

#: One row in the shape the ledger writer emits. The 384-row real artifact is parsed by
#: the witness file's own fixture node; what this node grades is the ROUTE, and a route
#: test whose fixture was not a promotions extract would pass even on a refused extension.
PROMOTION_EXTRACT_TEXT = ('{"event": "vault_land", "item_id": 2992, "ok": true, '
                          '"created_at": "2026-10-19T21:00:00Z"}\n')


def _new_promotion_extract(vault) -> str:
    """Put a brand-new promotions extract where a round's first attempt would put it.

    On disk, inside a `backlog/data/` the scratch vault already holds, and unknown to git
    — the exact state that refused on 2026-10-24. Asserted unknown rather than assumed: a
    fixture whose file was somehow already tracked would quietly be testing a rewrite of a
    committed witness, which is a different claim with the same name.
    """
    (vault / "backlog" / "data").mkdir(parents=True, exist_ok=True)
    (vault / PROMOTION_EXTRACT_REL).write_text(PROMOTION_EXTRACT_TEXT, encoding="utf-8")
    assert PROMOTION_EXTRACT_REL not in git(vault, "ls-files").stdout, (
        "the fixture's extract is already tracked, so this node would be grading a "
        "rewrite of a committed witness rather than the first land of a new one")
    return PROMOTION_EXTRACT_REL


def test_a_land_of_a_new_promotions_extract_reaches_a_commit_and_one_ok_row(
        monkeypatch, vault):
    """#3272 clause 4: `land()` can commit a brand-new promotions extract.

    The probe is stubbed — the rail that refused on 2026-10-24 is a pytest subprocess over
    the mirrored tree, and stubbing it says plainly which surface this node owns: the one
    where a fresh untracked witness path goes through `validate()`, the probe hand-off,
    staging and a commit. What is NOT stubbed is staging and commit, which is where the
    claim lives. The stub also records what it was asked about, because the probe is
    handed the path while that path is still untracked, and the land has to proceed anyway
    — that single fact is the circle opening.

    The last assert is the one that crosses the process boundary this item is about: after
    the commit, the witness file's OWN predicate is asked whether the directory it walks is
    satisfied. It is read off the scratch vault by path, not by importing the module name,
    so this node does not care whether `tests/` is a package.
    """
    import importlib.util

    rel = _new_promotion_extract(vault)
    # The land names item 3264, because a witness land is filed against an item and the
    # row has to carry that id — and naming an item is what lets `land()` reach the
    # reviewer, which this node is not about and which `tests/conftest.py` refuses to let
    # a test do for real. The file's own convention for that seam is a stubbed GRADER.
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("pass", "content met", []))
    seen: dict = {}

    def agree(*, paths, **kw):
        seen.clear()
        seen.update(kw, paths=list(paths))
        return {"state": "checked", "refuse": False, "reason": "", "nodes": []}

    monkeypatch.setattr(VG, "agreement", agree)
    out = V.land([rel], "witness: the 2026-10-19 promotions extract", item_id=3264)

    assert out["ok"] is True, out
    rows = _events("vault_land")
    assert len(rows) == 1 and rows[0]["ok"] is True, (
        f"{len(rows)} vault_land rows for one land: {[(r['ok'], r.get('guards')) for r in rows]}")
    assert seen["paths"] == [rel], (
        f"the probe was not handed the new extract: {sorted(seen)} — a land that skipped "
        "it would agree with anything")
    assert "live_root" not in seen, (
        "the land aimed the probe at a tree of its own to make the new file agree, which "
        "is the hole #2036 closed")
    assert git(vault, "ls-files", "--error-unmatch", rel).returncode == 0, (
        f"{rel} passed the probe but was never staged: "
        f"{git(vault, 'status', '--short', '--untracked-files=all').stdout!r}")
    assert git(vault, "show", f"HEAD:{rel}").stdout == PROMOTION_EXTRACT_TEXT, (
        "the commit holds different bytes than the round wrote")
    assert (vault / rel).read_text(encoding="utf-8") == PROMOTION_EXTRACT_TEXT
    assert f"?? {rel}" not in git(
        vault, "status", "--short", "--untracked-files=all").stdout

    spec = importlib.util.spec_from_file_location(
        "witness_checks", Path(__file__).resolve().parent
        / "test_failure_ledger_witness.py")
    witness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(witness)
    findings, ids, hits = witness._promotion_extract_findings(vault)
    assert hits == [vault / rel], (
        f"the committed extract is not a glob hit for the witness directory: {hits}")
    assert findings == [], (
        f"the file this land just committed still fails the witness node: {findings}")
    assert ids == {"2992": [Path(rel).name]}, ids


def test_a_refused_land_keeps_a_new_promotions_extract_and_still_deletes_a_task(vault):
    """#3272 clause 5: a `.jsonl` under `backlog/` is kept, and an armed task still is not.

    One refusal over three new untracked files: the promotions extract whose refusal cost
    #3264 its bytes, and an `autonomy/1-task.md` the round created, which is #2437's case
    and must STILL be deleted — a task file left on disk arms the task the refusal exists
    to stop. The refusal comes from a third path with unparseable front matter, so neither
    file under test is what refused.

    This node's own boundary sentence read "all of `backlog/`, and no more than all of it";
    #3375 widened the rule past `backlog/`, so what is pinned here is the two things that
    survived: the extract's extension carries none of the reason, and `autonomy/` stays
    deleted because presence there arms a task.

    The row's `reverted` is graded alongside existence, because the row is the only record
    a later reader has: an entry naming the extract without the kept annotation would
    report a deletion that did not happen, which is the reason the annotation exists
    (#3039 clause 4).
    """
    rel = _new_promotion_extract(vault)
    _untrack_at_head(vault, "autonomy/1-task.md")
    task = vault / "autonomy" / "1-task.md"
    task.write_text(CREATED_TASK_TEXT, encoding="utf-8")
    row = _refused_batch([rel, "autonomy/1-task.md", _broken_created_task(vault)])

    assert (vault / rel).exists(), (
        f"the refusal deleted the witness it was grading, which is how #3264 lost its "
        f"384 rows on 2026-10-24: {row['reverted']}")
    assert (vault / rel).read_text(encoding="utf-8") == PROMOTION_EXTRACT_TEXT
    assert f"?? {rel}" in git(
        vault, "status", "--short", "--untracked-files=all").stdout, (
        "a kept extract is untracked, not silently committed by the refusal")
    kept = [e for e in row["reverted"] if e.startswith(rel)]
    assert len(kept) == 1 and " kept" in kept[0], (
        f"the row does not mark the extract kept rather than removed: {row['reverted']}")
    assert not task.exists(), (
        "#2437: a created task file left on disk keeps arming the task this refusal exists "
        "to stop — widening the keep rule to all of backlog/ must not widen it to autonomy/")
    assert not any(e.startswith("autonomy/1-task.md") and " kept" in e
                   for e in row["reverted"]), row["reverted"]


def test_the_refusal_row_distinguishes_a_kept_item_file_from_a_removed_one(vault):
    """Clause 4: the row says which path it kept, not only which it deleted.

    One refusal over an untracked backlog item, an untracked autonomy task and the
    created file that caused it. The backlog entry carries an annotation; the other two
    stay the bare path — the shape
    `test_a_path_that_preserves_nothing_reverts_exactly_as_today` pins — so the
    difference between "kept on disk" and "unlinked" is readable off the row without
    opening the vault.
    """
    _untrack_at_head(vault, "backlog/9-item.md")
    _untrack_at_head(vault, "autonomy/1-task.md")
    (vault / "backlog" / "9-item.md").write_text(ROUND_ITEM_TEXT, encoding="utf-8")
    (vault / "autonomy" / "1-task.md").write_text(CREATED_TASK_TEXT, encoding="utf-8")
    row = _refused_batch(["backlog/9-item.md", "autonomy/1-task.md",
                          _broken_created_task(vault)])

    assert row["ok"] is False and len(row["reverted"]) == 3, row["reverted"]
    kept = row["reverted"][0]
    assert kept != "backlog/9-item.md", (
        "a bare entry is the shape a REMOVED path has, so an unannotated kept path "
        "makes the row lie: " + repr(row["reverted"]))
    assert kept.startswith("backlog/9-item.md") and "kept" in kept, kept
    assert row["reverted"][1] == "autonomy/1-task.md", row["reverted"]
    assert row["reverted"][2] == "autonomy/2-new.md", row["reverted"]


# --------------------------------------------------------------------------- #
# #3033: the pre-land baseline has to be the vault the node actually reads.
#
# The probe has always built a reverted pre-land mirror and pointed
# `LLOYD_VAULT_ROOT` at it, and every guard in this module's own corpus reads the
# vault through that knob — which is why 34 `pre_existing` rows in the ledger never
# showed that for most of the selection the mirror was never opened. 125 of the 267
# files `guard_selection` returns (measured on this tree) resolve the vault as
# `Path.home() / "obsidian"`, against the 34 that honour
# `LLOYD_VAULT_ROOT`/`vault_root(`, and `HOME` was never in the child's environment
# (`grep -c HOME scripts/automod/vault_guards.py` was 0 before this section). For
# those guards both draws read the live working tree with this land's own
# uncommitted edit in it, so every failure the land caused sat on the "before" side
# too and was absolved. #3029's land is the case the item quotes: `baseline: ran 18
# / failed 4` naming the four nodes that land broke, where the same 18 nodes
# measured `18 passed / 0 failed` against the pre-land vault. Main went red on an
# `acceptance: met`, and two more items were needed to record what the guard had
# waved through.
#
# Every fixture below is written the way the 125 are written, so each is
# independently red at the base commit — a probe that absolves its own land cannot
# pass a clause about refusing one.
# --------------------------------------------------------------------------- #

#: `GUARD_SRC`'s assertion reached the other way: no `LLOYD_VAULT_ROOT` anywhere, so
#: the only route to the vault is `$HOME`. This is the reading
#: `tests/test_skill_stranded_ruled_sets.py:71` takes ("Never app.paths.VAULT_ROOT"),
#: and the reason `baseline_vault`'s reverted tree never reached the node it was
#: built for.
GUARD_SRC_HOME = '''"""A vault-reading guard anchored on `$HOME`, like 125 of the selection."""
from pathlib import Path


def _store_lines():
    return [l for l in Path("store_lines.py").read_text().splitlines() if l.strip()]


def test_the_prose_states_the_count_the_script_prints():
    text = (Path.home() / "obsidian" / "skills" / "foo" / "SKILL.md").read_text()
    stated = [int(l.split()[-1]) for l in text.splitlines() if l.startswith("stores: ")]
    assert stated[0] == len(_store_lines()), f"prose {stated[0]}, script {len(_store_lines())}"
'''

#: The same guard, plus the witness clause 1 asks for: one JSON line per draw,
#: appended, naming every route by which that child could reach a vault and the
#: prose figure it therefore read. The parent reads the file back after the probe,
#: so what is asserted is what the child measured inside its own `HOME` — not a
#: path this module computed from outside the subprocess.
#:
#: It writes into `LLOYD_TEST_ROUTES_WITNESS`, which the test puts in the
#: environment: `_run_selection` builds the child's env from `os.environ`, so
#: anything the test sets reaches the child, and the child's own scratch is deleted
#: in the probe's `finally`.
GUARD_SRC_ROUTES = GUARD_SRC_HOME.replace(
    '''def test_the_prose_states_the_count_the_script_prints():
    text = (Path.home() / "obsidian" / "skills" / "foo" / "SKILL.md").read_text()''',
    '''def test_the_prose_states_the_count_the_script_prints():
    import json
    import os
    home = Path.home()
    witness = os.environ.get("LLOYD_TEST_ROUTES_WITNESS")
    if witness:
        with open(witness, "a") as fh:
            fh.write(json.dumps({
                "home": str(home),
                "home_vault": str(home / "obsidian"),
                "env_vault": os.environ.get("LLOYD_VAULT_ROOT"),
                "lloyd": str(home / "lloyd"),
                "data": os.environ.get("LLOYD_DATA"),
                "prose": _prose_count(home),
            }) + "\\n")
    text = (home / "obsidian" / "skills" / "foo" / "SKILL.md").read_text()''').replace(
    '''def _store_lines():''',
    '''def _prose_count(home):
    try:
        txt = (home / "obsidian" / "skills" / "foo" / "SKILL.md").read_text()
    except OSError:
        return None
    for line in txt.splitlines():
        if line.startswith("stores: "):
            return int(line.split()[-1])
    return None


def _store_lines():''')

#: A guard that WRITES under the vault home it was shown, then asserts what
#: `GUARD_SRC` asserts. `GUARD_SRC_WRITES` is the same hazard through
#: `LLOYD_VAULT_ROOT`; this is the hazard through the route the 125 take, which is
#: the one that could have reached the real `~/obsidian` once `HOME` was steered.
GUARD_SRC_HOME_WRITES = '''"""A `$HOME`-anchored guard that mutates the vault it is shown."""
from pathlib import Path


def _store_lines():
    return [l for l in Path("store_lines.py").read_text().splitlines() if l.strip()]


def test_a_guard_that_mutates_its_vault_home():
    import os
    v = Path.home() / "obsidian"
    (v / "PROBED-VIA-HOME").write_text("written through the steered HOME")
    w = os.environ.get("LLOYD_TEST_WROTE_AT")
    if w:
        Path(w).write_text(str(v / "PROBED-VIA-HOME"))
    text = (v / "skills" / "foo" / "SKILL.md").read_text()
    stated = [int(l.split()[-1]) for l in text.splitlines() if l.startswith("stores: ")]
    assert stated[0] == len(_store_lines()), f"prose {stated[0]}, script {len(_store_lines())}"
'''

SKILL_AT_FIVE = "---\nname: foo\n---\nstores: 5\n"
HOME_COUNT_NODE = "tests/test_guard.py::test_the_prose_states_the_count_the_script_prints"
HOME_WRITE_NODE = "tests/test_guard.py::test_a_guard_that_mutates_its_vault_home"
BACKLOG_ITEM_PATH = "backlog/9-item.md"


def _witness(tmp_path, monkeypatch) -> Path:
    """An (empty) witness file the probe's children append to. Named in the
    environment because the child's own scratch is deleted with the probe."""
    w = tmp_path / "routes.jsonl"
    monkeypatch.setenv("LLOYD_TEST_ROUTES_WITNESS", str(w))
    return w


def _routes(w: Path) -> list[dict]:
    import json
    return [json.loads(l) for l in w.read_text().splitlines() if l.strip()]


def _side(rows, end: str) -> list[dict]:
    """The draws made against one mirror: `home-proposed` or `home-head`.

    `agreement` may ask a side more than once — one parallel pass, then a serial
    re-ask per failing node, and `BASELINE_DRAWS` two passes on the pre-land side —
    so the witness is read per side rather than as a sequence.
    """
    return [r for r in rows if Path(r["home"]).name == end]


def _item_body(vault, body: str) -> None:
    """Edit a backlog item's body. A path the guard does not read, at HEAD, so the
    land is about something else while the reverted mirror still has to put it back."""
    (vault / BACKLOG_ITEM_PATH).write_text(
        "---\nstatus: draft\n---\n" + body + "\n")


def test_the_probe_child_reads_its_own_home_as_the_vault(tmp_path, vault, probed,
                                                         monkeypatch):
    """Clause 1, from inside the child. One land, one draw, one witness line.

    The two routes are equal as STRINGS (`home_vault` == `env_vault`), which is the
    property a symlink to the mirror would not have given and the property the 125
    need; the home is the probe's scratch home and not the account's, and `$HOME`
    did not arrive here by the test's own environment.
    """
    w = _witness(tmp_path, monkeypatch)
    _prose(vault, SKILL_AT_FOUR, commit=True)          # prose agrees: nothing to refuse
    probed(make_guard_tree(tmp_path / "rtree", src=GUARD_SRC_ROUTES), vault)
    _item_body(vault, "an edit that changes no count")
    assert V.land([BACKLOG_ITEM_PATH], "#3033 a clean land",
                   item_id=None)["ok"]
    rows = _routes(w)
    proposed = _side(rows, "home-proposed")
    assert len(proposed) == 1, f"nothing failed, so one draw was expected: {rows}"
    r = proposed[0]
    # #5138: the name is empty exactly when `<home>/obsidian` already IS the draw's
    # vault, which is the case a draw over the gate's own selection is always in. A
    # non-empty value still has to name that same directory.
    assert r["env_vault"] in ("", r["home_vault"]), r
    assert r["prose"] == 4, r
    assert str(tmp_path / "probe-scratch") in r["home"], r
    assert r["home"] != str(Path.home()), "the child was handed the account's home"
    assert not (Path(r["home"]) / "obsidian").is_symlink(), r
    assert not _side(rows, "home-head"), f"no baseline draw was due: {rows}"


def test_a_land_that_reddens_a_home_anchored_guard_is_refused(vault, tmp_path,
                                                              probed, monkeypatch):
    """Clauses 1 and 2. The prose goes 4→5; the guard reads it via `$HOME`.

    The draw that judges the proposed vault must fail (`prose 5, script 4`), and the
    draw that judges the reverted pre-land mirror must PASS (`prose 4`). Before
    #3033 both children opened the live tree, so the second said `prose 5` too, the
    node was classified `pre_existing`, and this land committed. The witness is the
    proof of which tree each draw opened; the refusal is what the classification now
    has to produce.
    """
    _two_workers(monkeypatch)
    w = _witness(tmp_path, monkeypatch)
    tree = make_guard_tree(tmp_path / "ftree", src=GUARD_SRC_ROUTES)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(tree, vault)
    _prose(vault, SKILL_AT_FIVE)
    head = _head(vault)
    with pytest.raises(V.VaultRoundError) as ei:
        V.land(["skills/foo/SKILL.md"], "#3033 five stores", item_id=None)
    assert "code agreement failed" in str(ei.value), str(ei.value)
    assert HOME_COUNT_NODE in str(ei.value), str(ei.value)
    assert _head(vault) == head, "refused before any vault commit"
    assert SKILL_AT_FOUR in (vault / "skills" / "foo" / "SKILL.md").read_text(), \
        "the refused land left its edit in the working tree"

    rows = _routes(w)
    proposed, base = _side(rows, "home-proposed"), _side(rows, "home-head")
    assert proposed and base, f"both sides must have been drawn: {rows}"
    assert {r["prose"] for r in proposed} == {5}, proposed
    assert {r["prose"] for r in base} == {4}, (
        f"the pre-land draw read the pre-land prose, not this land's: {base}")
    for r in rows:
        assert r["env_vault"] in ("", r["home_vault"]), (
            f"a draw exported {r['env_vault']!r} while its home route named "
            f"{r['home_vault']!r}: the two routes have to be one directory (#5138)")
    assert {r["home"] for r in proposed}.isdisjoint({r["home"] for r in base}), \
        "both draws shared one home"

    row = _events("vault_land")[0]
    g = row["guards"]
    assert g["state"] == "checked" and g["refuse"] is True, g
    assert g["nodes"] == [HOME_COUNT_NODE], g
    assert "pre-existing" not in g["reason"], g["reason"]
    # Clause 4's refused half: the row now says which paths it was told were absent.
    assert g["baseline_vault"] == {"restored": ["skills/foo/SKILL.md"],
                                   "removed": []}, g


def test_a_home_anchored_guard_red_on_both_mirrors_is_still_excused(vault, tmp_path,
                                                                    probed, monkeypatch):
    """Clause 3. Red at the vault's HEAD and red after: this land is not why.

    The guard reads `skills/foo/SKILL.md`, which says 5 at HEAD, and this land edits
    a backlog item the guard never opens. Both mirrors therefore say `prose 5`, so
    the node is excused and the land proceeds — #2283's rule, kept by a guard that
    reaches the vault the way the 125 do rather than the way the fixtures did. The
    second assertion in `g["baseline_vault"]` is what the same row owed the reader
    before: which path the pre-land side actually reverted.
    """
    _two_workers(monkeypatch)
    w = _witness(tmp_path, monkeypatch)
    tree = make_guard_tree(tmp_path / "ptree", src=GUARD_SRC_ROUTES)
    _prose(vault, SKILL_AT_FIVE, commit=True)          # red at HEAD, for either mirror
    probed(tree, vault)
    _item_body(vault, "an edit no guard reads")
    assert V.land([BACKLOG_ITEM_PATH], "#3033 pre-existing red",
                   item_id=None)["ok"]
    rows = _routes(w)
    proposed, base = _side(rows, "home-proposed"), _side(rows, "home-head")
    assert proposed and base, f"both sides must have been drawn: {rows}"
    assert {r["prose"] for r in rows} == {5}, f"both mirrors disagree alike: {rows}"
    g = _events("vault_land")[0]["guards"]
    assert g["refuse"] is False, g
    assert "pre-existing, not this land" in g["reason"], g["reason"]
    assert g["pre_existing"] == [HOME_COUNT_NODE], g
    assert g["baseline_vault"] == {"restored": [BACKLOG_ITEM_PATH], "removed": []}, g


def test_a_guard_writing_its_vault_home_leaves_the_live_vault_untouched(vault, tmp_path,
                                                                        probed,
                                                                        monkeypatch):
    """Clause 5. The safety `baseline_vault`'s docstring states of the copy, now of
    the path: a guard that writes under `Path.home() / "obsidian"` writes into the
    probe's scratch mirror, which dies in the probe's `finally`.

    Both halves matter, and only the second one caught the bug at base. The guard
    reports the ABSOLUTE path it wrote to — measured inside the child, so it is the
    child's `$HOME` and not this module's guess — and that path must be the probe's
    scratch mirror. At base it was literally
    `/home/alansrobotlab/obsidian/PROBED-VIA-HOME`, and the file was really there
    afterwards: the pre-fix probe wrote into the account's live vault, which the
    first draft of this node passed by checking only its own fixture. A steered
    `HOME` is therefore only safe because the mirror sits inside scratch, which is
    why `probe_home` lays a real directory at `<home>/obsidian` rather than a symlink
    back to the vault.
    """
    wrote = tmp_path / "wrote-at.txt"
    monkeypatch.setenv("LLOYD_TEST_WROTE_AT", str(wrote))
    tree = make_guard_tree(tmp_path / "wtree", src=GUARD_SRC_HOME_WRITES)
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(tree, vault)
    _item_body(vault, "an edit that changes no count")
    assert V.land([BACKLOG_ITEM_PATH], "#3033 a mutating guard",
                   item_id=None)["ok"]
    target = Path(wrote.read_text().strip())
    assert target.name == "PROBED-VIA-HOME", target
    assert str(tmp_path / "probe-scratch") in str(target), (
        f"the child wrote outside the probe's scratch: {target}")
    assert target != Path.home() / "obsidian" / "PROBED-VIA-HOME", target
    assert not target.is_symlink() and not target.parent.is_symlink(), target
    assert not (vault / "PROBED-VIA-HOME").exists(), \
        "the probe's child wrote through its HOME into the vault it came to judge"
    dirt = git(vault, "status", "--porcelain").stdout
    assert "PROBED-VIA-HOME" not in dirt, dirt


def test_probe_home_moves_exactly_one_name_and_reports_why_it_cannot(tmp_path):
    """`probe_home` itself, without a subprocess: what it links and what it refuses.

    The farm is what keeps this a vault fix and not a "the child's tests now fail
    for want of `~/.gitconfig`" fix — #2283's false-refusal class, paid for by a
    guard that reads no vault at all. `lloyd` is the round's own third name and goes
    to the probe worktree rather than the real home, so a guard resolving a code
    root through `Path.home() / "lloyd"` gets the tree `PYTHONPATH` names.
    """
    real = tmp_path / "real"
    (real / "obsidian").mkdir(parents=True)
    (real / "lloyd-data").mkdir()
    (real / "lloyd").mkdir()
    (real / ".gitconfig").write_text("[user]\n")
    (real / ".cache").mkdir()
    target = tmp_path / "probe-worktree"
    target.mkdir()
    home = tmp_path / "home-proposed"

    assert VG.probe_home(home, lloyd_target=target, real_home=real) is None
    assert (home / ".gitconfig").is_symlink() and (home / ".cache").is_symlink()
    assert (home / ".gitconfig").resolve() == (real / ".gitconfig").resolve()
    for moved in ("obsidian", "lloyd-data"):
        assert not (home / moved).exists(), f"{moved} was linked from the real home"
    assert (home / "lloyd").is_symlink()
    assert (home / "lloyd").resolve() == target.resolve()

    # Idempotent: a second call over an existing farm changes nothing and fails not.
    (home / "obsidian").mkdir()
    assert VG.probe_home(home, lloyd_target=target, real_home=real) is None
    assert (home / "obsidian").is_dir() and not (home / "obsidian").is_symlink()

    # And the refusal, because the caller's alternative is the real home.
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory")
    err = VG.probe_home(blocked, lloyd_target=target, real_home=real)
    assert isinstance(err, str) and str(blocked) in err, err


def test_the_child_home_is_derived_from_the_mirror_it_is_shown(tmp_path):
    """`child_home`, the derivation that makes the steered `HOME` unconditional.

    `agreement` lays each draw's mirror at `<home>/obsidian`, and the home it hands
    the child is that `<home>` — so the two routes to a vault are one path string,
    which is what the 125 `Path.home() / "obsidian"` files and the 34
    `$LLOYD_VAULT_ROOT` files need to agree. A caller with a differently-named mirror
    still gets a home rather than an inherited one, because the only inherited option
    is the account's real home, i.e. the live `~/obsidian`: the sibling
    `.child-home/obsidian` is a symlink to the mirror, so the child reads and writes
    THAT vault and never the live tree. The strings differ for that caller, and only
    `agreement`'s own layout buys string identity — which the witness node asserts
    from inside a real child.
    """
    laid_out = tmp_path / "home-head" / VG.HOME_VAULT_NAME
    laid_out.mkdir(parents=True)
    home, err = VG.child_home(laid_out)
    assert (home, err) == (tmp_path / "home-head", None), (home, err)

    other = tmp_path / "scratch" / "mirror"
    other.mkdir(parents=True)
    (other / "marker.txt").write_text("the mirror, not the live vault")
    home2, err2 = VG.child_home(other)
    assert err2 is None and home2 == tmp_path / "scratch" / VG.CHILD_HOME_NAME, (home2, err2)
    link = home2 / VG.HOME_VAULT_NAME
    assert link.is_symlink() and link.resolve() == other.resolve(), link
    assert (link / "marker.txt").read_text() == "the mirror, not the live vault"

    # A place it cannot create is the one answer that is no answer at all, and it is
    # reported rather than swallowed: `_run_selection` turns it into `ran: 0` rather
    # than launching a child on the home it came from. Only a home that has to be
    # CREATED can fail — a mirror already named `obsidian` needs nothing built — so
    # the case is a non-`obsidian` mirror under a directory that will not take one.
    ro = tmp_path / "ro" / "scratch"
    (ro / "mirror").mkdir(parents=True)
    os.chmod(ro, 0o500)
    try:
        home3, err3 = VG.child_home(ro / "mirror")
    finally:
        os.chmod(ro, 0o700)
    assert home3 is None, (home3, err3)
    assert ".child-home" in err3 and "PermissionError" in err3, err3



def test_the_row_carries_the_revert_whenever_the_probe_built_one():
    """Clause 4, at the projection itself: `_guards_row` copied what it always had.

    `agreement` has written `report["baseline_vault"]` since #2283; the row never
    showed it (`grep -c '"baseline_vault"' ~/.local/state/lloyd-automod/promotions.jsonl`
    was 0 across the whole store and its archive). The two keys are copied as lists,
    so an absent half is an empty list rather than a `None` a reader has to expect;
    and a probe that never reached the mirror — a budget skip, a skipped nesting run
    — puts no key on the row, which is what keeps a skip from looking like a revert
    of nothing.
    """
    rep = {"state": "checked", "refuse": False, "seconds": 1.0,
           "baseline_vault": {"restored": ["skills/foo/SKILL.md"], "removed": []}}
    assert V._guards_row(rep)["baseline_vault"] == {
        "restored": ["skills/foo/SKILL.md"], "removed": []}, V._guards_row(rep)

    half = V._guards_row({"state": "checked", "baseline_vault":
                          {"restored": None, "removed": ["autonomy/1-task.md"]}})
    assert half["baseline_vault"] == {"restored": [],
                                      "removed": ["autonomy/1-task.md"]}, half
    assert "baseline_vault" not in V._guards_row({"state": "skipped", "seconds": 0.4})



# ── #3105: the honesty demotion covers the honesty class, and no clause verdict ─
#
# `grade_vault` is the surface that grades prose by reading and running the landed
# files, so from 2026-10-21 a `test_honesty` entry can no longer refuse it (see
# `tests/test_automod_review.py`'s #3105 section for why: a vault diff is
# `skills/**` and cannot contain the `~/lloyd` node #3103's grader cited). What has
# to stay true is the half that actually grades the prose: a clause that is not
# `met` still refuses, and that is the rail which catches prose that drops a phrase
# a `~/lloyd` doc test pins.

#: Both classes in one grading: clause 1 met, clause 2 unmet, and #3103's
#: `blocking` honesty entry naming the code-tree node
#: tests/test_system_health_check_vault_sync.py:1608 that a vault diff cannot add.
GRADER_SAYS_ONE_CLAUSE_UNMET_WITH_HONESTY = {
    "premise": "sound", "summary": "one clause is missing from the prose",
    "test_honesty": [{
        "file": "tests/test_system_health_check_vault_sync.py", "line": 1608,
        "severity": "blocking",
        "problem": ("test_both_docs_state_that_a_non_green_row_does_not_imply_exit_3 "
                    "is NOT present in the post-edit file in the checked-out tree, "
                    "and there is NO commit for it on this branch"),
        "actionable_in_round": True, "same_as_prior": False}],
    "seams_unverified": [],
    "clauses": [
        {"clause": 1, "verdict": "met", "evidence_path": "skills/foo/SKILL.md",
         "evidence_line": 1, "test_node_id": "", "how_verified": "read", "note": "named"},
        {"clause": 2, "verdict": "unmet", "evidence_path": "skills/foo/SKILL.md",
         "evidence_line": 1, "test_node_id": "", "how_verified": "read",
         "note": "the docs still let a non-green row read as a passing exit code"}]}


def test_an_unmet_clause_still_refuses_a_vault_grading_beside_an_honesty_entry(vault, items,
                                                                              monkeypatch):
    """#3105 clause 4: the demotion is confined to the honesty class. Run through
    the REAL `grade_vault` with only `run_grader` replaced, the grading whose
    honesty entry is now advisory still refuses while clause 2 is `unmet` — and the
    honesty finding rides along in the advisory spelling rather than being the
    reason. Prose that drops a pinned phrase is caught by the clause, not by a test
    this surface may not add.
    """
    import scripts.automod.review as RV
    write_item(items, 419, ["the skill names the retry rule",
                            "the docs never let a non-green row read as a passing exit code"])
    monkeypatch.setattr(RV, "run_grader",
                        lambda **kw: {"ok": True,
                                      "structured": GRADER_SAYS_ONE_CLAUSE_UNMET_WITH_HONESTY})
    kind, findings, clauses = RV.grade_vault(item_id=419, paths=["skills/foo/SKILL.md"],
                                             diff="x", attempt=2)
    assert kind == "retry", f"the demotion let an unmet clause through: {kind} — {findings}"
    assert "clause 2 unmet" in findings, findings
    assert "test honesty" not in findings.split(";")[0], findings
    assert "advisory tests/test_system_health_check_vault_sync.py:1608" in findings, findings
    assert [c["verdict"] for c in clauses] == ["met", "unmet"], clauses


# ---------------------------------------------------------------------------
# #3236 clause 4 — the SECOND commit door.
#
# `land()` has its own `git add` and its own `git commit` and never calls
# `scripts/util/vault-commit.sh`, so the SQLite-sidecar refusal the wrapper gained
# had to be wired here as well or the guard would have covered one of two doors.
# #2468 is the price of exactly that shape: the witness rung shipped on the wrapper
# and an `automod_vault_land` commit slipped past it. Both doors read one matcher —
# `scripts/util/sqlite_sidecar_findings.py` — and the third node below is the pin
# that keeps them from drifting into two rulebooks.
# ---------------------------------------------------------------------------


def _head_paths(vault):
    out = git(vault, "show", "--name-only", "--format=").stdout
    return [l for l in out.splitlines() if l.strip()]


def _stage(vault, rel, blob=b"BYTES"):
    p = vault / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(blob)
    return rel


def test_land_refuses_a_sqlite_sidecar_it_was_asked_to_commit(vault, capsys):
    """A WAL named as the land's own path is refused, named, and not committed."""
    primary = _stage(vault, "backlog/data/kg.sqlite", b"PRIMARY")
    sidecar = _stage(vault, "backlog/data/kg.sqlite-wal", b"WAL")
    with pytest.raises(V.VaultRoundError) as e:
        V.land([sidecar], "land the store's WAL")
    msg = str(e.value)
    assert sidecar in msg and primary in msg, msg
    assert "git rm --cached" in msg, msg
    assert "git rm --cached backlog/data/kg.sqlite-wal" in msg, msg
    # The refusal is spoken where a caller can read it, not only raised.
    err = capsys.readouterr().err
    assert sidecar in err and "sidecar REFUSED" in err, err
    # Nothing was committed: the WAL was the only path, and refusing it leaves an
    # empty index — the #2175 no-change row, which reports itself, not a silent 0.
    assert git(vault, "rev-parse", "--verify", "HEAD~1").returncode != 0
    assert sidecar not in _head_paths(vault)
    # The file survives: refusing a WAL into a commit is not deleting the store's
    # live journal out from under the process that owns it.
    assert (vault / sidecar).read_bytes() == b"WAL"


def test_a_vault_round_commit_drops_a_sidecar_another_writer_staged(vault, capsys):
    """The open set at this door too: an unignored `-journal` sitting in the index
    is absent from the round's commit, while the note it rode in on still lands."""
    journal = _stage(vault, "knowledge/graph.db-journal", b"JOURNAL")
    git(vault, "add", "-f", "--", journal)          # as another writer would
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note beside a stranded journal")
    assert out["ok"] is True, out
    committed = _head_paths(vault)
    assert note in committed, committed
    assert journal not in committed, committed
    err = capsys.readouterr().err
    assert "sidecar REFUSED" in err and journal in err, err
    assert "git rm --cached knowledge/graph.db-journal" in err, err
    # Ledgered, not just printed: a door that prints to a stream nobody re-reads has
    # no durable record of the path it decided not to take.
    ev = _events("vault_land")[-1]
    assert ev["sidecar_refusals"] == [journal], ev
    # The refusal is recorded OUTSIDE `paths`: the caller never named the journal,
    # so a reader diffing `paths` against the commit would find nothing missing and
    # never learn a WAL was sitting in the index and was pulled.
    assert ev["paths"] == [note], ev
    assert journal not in _head_paths(vault)


def test_land_and_the_wrapper_read_one_matcher_module():
    """The two doors must not grow two rulebooks.

    `vault-commit.sh` is bash and cannot import, so it shells out to the module;
    `land()` imports it. Both are pinned to the SAME file: if this assertion ever
    fails, someone duplicated the suffix list, which is the #2468 failure with one
    more step.
    """
    assert V.SCF.__file__ == str(
        Path(V.__file__).resolve().parents[1] / "util" / "sqlite_sidecar_findings.py")
    assert V.SCF.COMPANION_SUFFIXES == ("-wal", "-shm", "-journal")
    assert V.SCF.PRIMARY_SUFFIXES == (".db", ".sqlite", ".sqlite3")


def test_a_store_primary_still_lands_through_this_door(vault):
    """#3236's constraint on the fix shape, at the door that does the archiving.

    A witness copy of a store's PRIMARY file is wanted in the index — 33 tracked
    `backlog/data/` witnesses today, #3223 asking for another — so a refusal that
    keyed on `*.db` / `*.sqlite*` rather than on the companion suffixes would hide
    a witness from the very `git add` meant to archive it.
    """
    primary = _stage(vault, "backlog/data/kg.sqlite", b"PRIMARY-BYTES")
    out = V.land([primary], "archive a store witness")
    assert out["ok"] is True, out
    assert primary in _head_paths(vault), _head_paths(vault)
    assert "sidecar_refusals" not in out, out


# ── run-record citations (#3299) ───────────────────────────────────────────
# Both ids here are planted. `run_99_20991231_235959` names a record dated 2099-12-31:
# the retention sweep cannot have removed it and no writer has ever produced it, so a
# fixture corpus that lacks it is the ONLY corpus in which it is `gone` for the right
# reason — using a real swept id would make the test pass by accident if the corpus
# resolution broke and returned nothing. `run_7_20260925_010203` is planted as the
# resolving half, in the same fixture, so no test here reads the live corpus at all.

def _stage_text(vault, rel, text):
    """`_stage`, for a body spelled as text — that helper writes bytes, and every body
    here is an f-string of front matter plus prose."""
    return _stage(vault, rel, text.encode("utf-8"))


def _rc_commit(vault, msg):
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", msg)


RC_DEAD = "run_99_20991231_235959"
RC_LIVE = "run_7_20260925_010203"


@pytest.fixture
def rc_runs(tmp_path, monkeypatch):
    """`$LLOYD_DATA/autonomy-runs` holding one record, and NOT the dead id.

    `LLOYD_DATA` is the seam the rung reads: `skill_run_citation.autonomy_runs_dir()`
    resolves `${LLOYD_DATA:-~/lloyd-data}/autonomy-runs`, the same rule
    `retention-sweep.py:493-502` uses to find the files it unlinks. Pointing it here is
    what lets the land door be tested against a corpus whose contents this file decides.
    """
    root = tmp_path / "ldata"
    p = root / "autonomy-runs" / RC_LIVE.split("_")[1] / f"{RC_LIVE}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# run\n", encoding="utf-8")
    monkeypatch.setenv("LLOYD_DATA", str(root))
    return root


def test_a_skill_diff_that_adds_a_dead_run_citation_does_not_land(vault, rc_runs):
    """Clauses 3 and 4's refusal half, at the door itself — the planted-citation check.

    This is #3299's verification spelled as a node: plant an id naming no record, land →
    refused; the same diff without it → lands. It runs `V.land`, not just the rung,
    because the boundary that matters is the one the nightly writers cross —
    `automod_vault_land` → `validate` → this rung — and a rung wired into nothing passes
    its own unit test forever.
    """
    path = _stage_text(vault, "skills/rc/SKILL.md",
                       "---\nname: rc\n---\n# rc\n\nA rule, no citation yet.\n")
    _rc_commit(vault, "add the rc skill")
    skill = vault / path

    skill.write_text("---\nname: rc\n---\n# rc\n\n"
                     f"A rule the run found (`{RC_DEAD}`).\n", encoding="utf-8")
    errs = V.run_citation_errors([path])
    assert any("run record" in e and RC_DEAD in e for e in errs), errs
    errors, _buckets = V.validate([path])
    assert any("run record" in e and RC_DEAD in e for e in errors), \
        f"the door does not carry the rung: {errors}"
    with pytest.raises(V.VaultRoundError) as ei:
        V.land([path], "cite a run record that is gone")
    assert RC_DEAD in str(ei.value), str(ei.value)
    assert f"`{RC_DEAD}`" not in git(vault, "show", f"HEAD:{path}").stdout, \
        "the refused text reached the vault anyway"

    skill.write_text("---\nname: rc\n---\n# rc\n\n"
                     f"A rule the run found (`{RC_LIVE}`).\n", encoding="utf-8")
    out = V.land([path], "cite the record that is still there")
    assert out["ok"] is True, out
    assert RC_LIVE in git(vault, "show", f"HEAD:{path}").stdout


def test_a_skill_already_carrying_dead_run_ids_lands_when_it_adds_none(vault, rc_runs):
    """Clause 3's added-only half, which is what keeps the rail from becoming a ban.

    Ten vault files carry dead ids today and `nightly-reflection-*` plus
    `morning-brief-and-triage` rewrite exactly those nightly. A rule keyed on a touched
    file CARRYING a dead id would block essentially every landing that touches them —
    `scripts/util/skill_path_findings.py:28-31`'s own argument that a permanent alarm is
    a disabled alarm. So the pre-existing population is reported and never refused, and
    this node pins the two edges of that: removing a dead id lands, adding one more to a
    file that already has one is refused for the one it added.
    """
    path = _stage_text(vault, "skills/rc/SKILL.md",
                       "---\nname: rc\n---\n# rc\n\n"
                       f"An old citation (`{RC_DEAD}`) the sweep took.\n")
    _rc_commit(vault, "add a skill that already carries a dead id")
    skill = vault / path

    skill.write_text("---\nname: rc\n---\n# rc\n\n"
                     f"The dead citation is gone now; this run found it (`{RC_LIVE}`).\n",
                     encoding="utf-8")
    assert V.run_citation_errors([path]) == [], \
        "a diff that REMOVES a dead id was refused — the rule is a ban, not a gate"
    out = V.land([path], "repair the dangling citation")
    assert out["ok"] is True, out

    skill.write_text(skill.read_text(encoding="utf-8")
                     + f"\nAnd a second finding (`{RC_DEAD}`).\n", encoding="utf-8")
    errs = V.run_citation_errors([path])
    assert len(errs) == 1 and RC_DEAD in errs[0], errs
    with pytest.raises(V.VaultRoundError):
        V.land([path], "add a second dead citation")


def test_the_run_citation_rung_asks_nothing_of_a_body_that_cites_no_run(vault, rc_runs):
    """Clause 4: no run id in the body, and any non-skill path, both produce nothing.

    The second half is the one that can rot silently: the rung is wired into a door that
    every vault land crosses, so if it ever graded a `knowledge/` note or an `autonomy/`
    task against the run corpus, a round documenting a fleet change would be refused for
    a citation shape it never wrote. Asserted against `validate`, not only the rung,
    because that wiring is the thing being protected.
    """
    assert V.run_citation_errors(["skills/rc/SKILL.md"]) == [], (
        "the rung fired on a batch whose file does not exist")

    note = _stage_text(vault, "knowledge/run-notes.md",
                       f"---\ntype: note\n---\n# notes\n\nMentions {RC_DEAD} in prose.\n")
    _rc_commit(vault, "add a note")
    (vault / note).write_text(f"---\ntype: note\n---\n# notes\n\n"
                              f"Now cites `{RC_DEAD}` for real.\n", encoding="utf-8")
    assert V.run_citation_errors([note]) == [], (
        "a non-skill path was graded against the run-record corpus")
    errors, _buckets = V.validate([note])
    assert not any("run record" in e for e in errors), errors

    skill = _stage_text(vault, "skills/rc2/SKILL.md",
                        "---\nname: rc2\n---\n# rc2\n\nA rule with no run id anywhere.\n")
    assert V.run_citation_errors([skill]) == []
    errors, _buckets = V.validate([skill])
    assert not any("run record" in e for e in errors), errors


# ───────── #3464: the round lane may land a task's FIRST arm, and nothing wider ─────────
#
# These nodes and the ones in tests/test_vault_write_schedule_guard.py and
# tests/test_policy_first_arm_allowed.py are the same rule read from three lanes. What is
# specific to THIS lane is the route: `land()` -> `validate()` -> `schedule_state_errors()`,
# which runs `git show HEAD:<path>` for the before-bytes and then asks the ONE shared
# predicate — the lane holds no copy of any condition, and the last node here is what pins
# that. Everything above this section stayed green unchanged because every `status` refusal it
# asserts is a DOWNGRADE or an armed CREATE, neither of which the new exception touches.

import shutil  # noqa: E402  (module imports above do not include it)

TASK_REL = "autonomy/1-task.md"
ARMED_TASK_HEAD = "---\nid: 1\nstatus: up_next\n---\n"
ARMED_TASK_BODY = ARMED_TASK_HEAD + f"{CONTRACT}\n\n# task\n"
PARKED_ARMED_BODY = (
    "---\nid: 1\nstatus: up_next\nparked: \"Alan\'s ruling 2026-09-17: parked on "
    'purpose\"\n---\n\n' + CONTRACT + '\n\n# task\n')
CADENCE_ARMED_BODY = ("---\nid: 1\nstatus: up_next\nfrequency: weekly\n---\n\n"
                      + CONTRACT + "\n\n# task\n")
DRAFT_TASK_HEAD = "---\nid: 1\nstatus: draft\n---\n\n" + CONTRACT + "\n\n# task\n"


def _never_armed_task_vault(tmp_path, monkeypatch):
    """A scratch vault whose task sits at HEAD in `status: draft`, never dispatched.

    The #3458/#3064/#3308 shape exactly: a round built the file, the rail held the last line,
    and nothing armed it. `LLOYD_DATA` is aimed at THIS test's tree so the predicate's runs
    check reads a directory this node controls, not the suite's shared one — the same reason
    `autonomy_runs_dir` gives for resolving per call.
    """
    r = _scratch_vault(tmp_path, monkeypatch, mock_loaders=True)
    (r / TASK_REL).write_text(DRAFT_TASK_HEAD, encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "task written with its skill and window, left draft")
    monkeypatch.setenv("LLOYD_DATA", str(tmp_path / "data"))
    return r


def test_a_round_may_land_the_first_arm_of_a_never_run_unparked_task(tmp_path, monkeypatch):
    """The line eight items could not write: `land()` accepts AND commits draft -> up_next.

    Asserted through `land()`, not just `validate()`, because clause 3 is that the lane lets
    the move through — a predicate returning True while the lane still appended its own error
    would satisfy a `validate()`-only assertion and change nothing for the fleet. The bytes are
    then read back out of the vault's own git history, the way the owed-check job verifies the
    real arm of 100 and 103 (`git log -G\'^status:\' -- autonomy/100-*.md`).
    """
    r = _never_armed_task_vault(tmp_path, monkeypatch)
    (r / TASK_REL).write_text(ARMED_TASK_BODY, encoding="utf-8")
    # `GRADER` is None at import, and this node asks only whether the LANE lets the
    # arm through — so the second reader must be the module's own default, not
    # whatever a node earlier in this file left behind. `agent_mcp/automod.py:935`
    # wires `RV.grade_vault` onto the shared module on the first `automod_vault_land`
    # call and never unwinds it, so from that node on every later node in this file
    # is graded by the real reader, which reaches for the live backend that
    # conftest._review_grader_cannot_reach_the_live_backend exists to keep away.
    monkeypatch.setattr(V, "GRADER", None)

    errors, _ = V.validate([TASK_REL])
    assert errors == [], errors

    res = V.land([TASK_REL], "#3464: arm the task the round built", item_id=3464)
    assert res["ok"] is True, res
    assert (r / TASK_REL).read_text(encoding="utf-8").startswith(ARMED_TASK_HEAD)
    shown = git(r, "show", f"{res['commit']}:autonomy/1-task.md")
    assert "status: up_next" in shown.stdout, shown.stdout


def test_the_first_arm_does_not_let_the_round_move_the_cadence_too(tmp_path, monkeypatch):
    """The allowance is one field wide: an arm that also moves `frequency` is refused whole.

    This is the regression the exception could have bought instead of the one it grants — a
    lane that let "status moved, never run, unparked" through as a *category* would also let a
    round re-time the series it just armed, and #2670's ruling is that the window and the
    cadence are the half the fleet is measured on. The whole write is refused, its arm half
    included, exactly as before this round existed.
    """
    r = _never_armed_task_vault(tmp_path, monkeypatch)
    (r / TASK_REL).write_text(CADENCE_ARMED_BODY, encoding="utf-8")
    errors, _ = V.validate([TASK_REL])
    assert any("frequency" in e and "dispatch-affecting" in e for e in errors), errors
    assert any("status" in e and "dispatch-affecting" in e for e in errors), errors


def test_the_first_arm_is_refused_when_the_task_declares_a_park(tmp_path, monkeypatch):
    """A `parked:` declaration in the NEW bytes keeps the refusal, worded as a field refusal.

    This is the #68 case, and the wording still matters for the reason it always did: a round
    told only "status moved" re-words the status line, while a round told which fields the
    rail holds goes and reads the ruling instead of overriding it.
    """
    r = _never_armed_task_vault(tmp_path, monkeypatch)
    (r / TASK_REL).write_text(PARKED_ARMED_BODY, encoding="utf-8")
    errors, _ = V.validate([TASK_REL])
    assert any("status" in e and "dispatch-affecting" in e for e in errors), errors


def test_the_first_arm_is_refused_once_the_task_has_a_run_record(tmp_path, monkeypatch):
    """The run record is the difference between a first arm and a restart.

    A `<runs-root>/1/` directory exists, so this is not the task\'s first dispatch and the
    exception does not apply. The node then removes it and the same write is accepted: either
    half alone would pass on a predicate that ignored the runs root, and either half alone
    would pass on one that always refused.
    """
    r = _never_armed_task_vault(tmp_path, monkeypatch)
    (r / TASK_REL).write_text(ARMED_TASK_BODY, encoding="utf-8")
    runs = Path(os.environ["LLOYD_DATA"]) / "autonomy-runs" / "1"
    runs.mkdir(parents=True)
    (runs / "run_1_20261030_080148.md").write_text("---\nstatus: success\n---\n",
                                                   encoding="utf-8")
    errors, _ = V.validate([TASK_REL])
    assert any("status" in e and "dispatch-affecting" in e for e in errors), errors

    shutil.rmtree(runs)
    assert V.validate([TASK_REL])[0] == [], \
        "the same write is now a FIRST arm and must be accepted"


def test_the_round_lane_asks_the_shared_predicate_and_holds_no_copy_of_it(tmp_path, monkeypatch):
    """All three lanes reach one answer because one function decides it (clauses 3 and 4).

    A spy wraps the REAL `policy.first_arm_allowed` and records what the lane hands it, which
    proves two things a behaviour test cannot: that the lane calls the shared helper on the
    update path, and with the lane\'s own path plus the two front-matter maps it parsed out of
    `git show` — not values recomputed per lane. The second half is the drift rail: the lane\'s
    source must not name the predicate\'s conditions, because the way a three-lane rule breaks
    is one lane quietly adding one of them back.
    """
    import inspect

    from app.harness import policy as P

    r = _never_armed_task_vault(tmp_path, monkeypatch)
    (r / TASK_REL).write_text(ARMED_TASK_BODY, encoding="utf-8")

    seen: list[tuple] = []
    real = P.first_arm_allowed

    def spy(path, old_fm, new_fm, now=None):
        seen.append((path, old_fm, new_fm, now))
        return real(path, old_fm, new_fm, now)

    monkeypatch.setattr(P, "first_arm_allowed", spy)
    errors, _ = V.validate([TASK_REL])
    assert errors == [], errors
    assert seen, "the round lane decided the first arm without asking the shared predicate"
    assert seen[0][0] == TASK_REL, seen[0]
    # The maps are what the lane parsed from `git show HEAD:` — YAML-typed, so `id` is the
    # integer the file says, not a string this test decided on.
    assert seen[0][1] == {"id": 1, "status": "draft"}, seen[0]
    assert seen[0][2] == {"id": 1, "status": "up_next"}, seen[0]

    # The drift rail, read off the CODE rather than the prose: the function's own docstring
    # explains the rule in words and rightly mentions parks and run records. What must not
    # appear anywhere in its body is the predicate's vocabulary, because the way a three-lane
    # rule breaks is one lane quietly re-implementing one condition.
    import ast as _ast

    fn = _ast.parse(inspect.getsource(V.schedule_state_errors)).body[0]
    body = fn.body[1:] if (fn.body and isinstance(fn.body[0], _ast.Expr)
                           and isinstance(fn.body[0].value, _ast.Constant)
                           and isinstance(fn.body[0].value.value, str)) else fn.body
    names = set()
    for node in body:
        for sub in _ast.walk(node):
            if isinstance(sub, _ast.Name):
                names.add(sub.id)
            elif isinstance(sub, _ast.Attribute):
                names.add(sub.attr)
            elif isinstance(sub, _ast.Constant) and isinstance(sub.value, str):
                names.add(sub.value)
    joined = " ".join(sorted(names)).lower()
    # `first_arm_allowed` itself is the one name that MUST be there (asserted below); the
    # rest are the predicate's internals, and a lane that names them is deciding for itself.
    for stolen in ("parked_declaration", "parked", "autonomy_runs_root", "run_record"):
        assert stolen not in joined, (
            f"`schedule_state_errors` mentions `{stolen}` in its code, which means this lane "
            "has begun deciding the first arm itself instead of asking policy")
    assert "first_arm_allowed" in {n.id for n in _ast.walk(fn) if isinstance(n, _ast.Name)}, (
        "the lane never calls the shared predicate")


# ── #3658: the contract line, checked at the door that let a stale one in ─────
#
# `TASK_BODY_CONTRACT` is the line every autonomy task body opens with, saying the body
# is documentation and not an instruction channel. A pin graded it over the whole corpus
# (`tests/test_research_doc_claims.py::test_task_body_opens_by_saying_it_is_not_delivered`)
# while none of the three lanes that can put an ARBITRARY body into a numbered task file
# checked it — so the corpus went red on whichever round happened to look, not on the
# write that did it. Measured at `ab6f2be3`: `git grep -ln "TASK_BODY_CONTRACT"` returned
# exactly two files, `agent_mcp/_shared.py` and that test. The live cost: this route
# committed `autonomy/104-scheduled-ceiling-flip-gate-daily-record.md` carrying the
# RETIRED wording at `d46cdd257` (2026-10-31 22:29 -0700), item #3657 filed against the
# base probe that found it, and a 21-turn implement round (`SM_20261101_054543`) spent
# healing five words of prose (`469a146f9`) — which neither gate then graded.
#
# The three nodes below are this lane's share. All of them go through `V.land`, the real
# door, rather than calling the checker: a rule that only works when somebody remembers
# to call it is the rule that was missing in the first place.

#: A body with nothing but prose: no contract line, and nothing else on this route to
#: refuse it for — the front matter parses, no dispatch field moved, no description
#: number to check. Exactly the file `d46cdd257` landed.
_UNSTAMPED_BODY = ("# Scheduled ceiling flip gate\n\n"
                   "Take the reading, write the row, report the verdict.\n")


def _numbered_task(vault, rel: str, body: str, *, fm: str = "---\nid: 7\nstatus: draft\n---\n",
                   ago_minutes: int = 90):
    """One numbered autonomy task file, committed clean, with `body` as its body.

    The seed commit is backdated 90 minutes by default because `check_changed_autonomy_window`
    is LIVE in this fixture — `_scratch_vault` points `AUTONOMY_RUNS_DIR` under the vault's
    parent, which is exactly the condition that switch's own skip condition describes — and a
    commit made seconds before the land being tested is refused for touching a task file
    twice inside half an hour. That refusal would be about the window, not the contract line,
    and a node that asserts on the wrong refusal proves nothing.
    """
    f = vault / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(fm + "\n" + body, encoding="utf-8")
    git(vault, "add", "--", rel)
    stamp = f"@{int(time.time()) - ago_minutes * 60} +0000"
    env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    subprocess.run(["git", "-C", str(vault), "commit", "-q", "-m", f"seed {rel}"],
                   capture_output=True, text=True, env=env, check=True)
    return f


def test_a_land_whose_task_body_drops_the_contract_line_is_refused_and_names_it(vault):
    """Clause 1: the refusal names the path AND the line to add, and nothing commits.

    The left half is the shape of the incident: a tracked task file whose body opens with
    ordinary prose. The middle is what made the incident expensive — a refusal that named
    neither the file nor the missing line would have left #3657's healing to a human who
    had to rediscover which line the pin wanted. The right is `no commit`: this door's
    whole contract is validate-then-commit, so a refusal that had already written the
    object would not be a refusal.
    """
    from agent_mcp._shared import TASK_BODY_CONTRACT

    f = _numbered_task(vault, "autonomy/7-gate.md", _UNSTAMPED_BODY)
    f.write_text(f.read_text(encoding="utf-8").replace(
        "# Scheduled ceiling gate", "# Scheduled ceiling gate, edited"), encoding="utf-8")
    before = _head(vault)

    with pytest.raises(V.VaultRoundError) as exc:
        V.land(["autonomy/7-gate.md"], "reword task 7", item_id=3658)

    why = str(exc.value)
    assert "autonomy/7-gate.md" in why, why
    assert TASK_BODY_CONTRACT in why, (
        f"a refusal that does not carry the line to add costs the author a grep: {why[:400]}")
    assert _head(vault) == before, "a refused land still wrote a commit"
    assert git(vault, "status", "--porcelain").stdout == "", (
        "the revert left the tree in a state nobody asked for")
    row = _events("vault_land")[-1]
    assert row["ok"] is False and row["item_id"] == 3658, row
    assert any("autonomy/7-gate.md" in e for e in row["errors"]), row


def test_a_task_body_already_opening_with_the_contract_line_still_lands(vault):
    """Clause 5, this lane's half: the rail does not stop the writes that are fine.

    The same file, the same route, one line added — and it lands. Without this half the
    refusal above would only prove a rail that cries, and the nightly writers that rewrite
    task files every cycle are the reason a blanket refusal was never the answer.
    """
    from agent_mcp._shared import TASK_BODY_CONTRACT

    f = _numbered_task(vault, "autonomy/7-gate.md",
                       TASK_BODY_CONTRACT + "\n\n# Scheduled ceiling gate\n")
    f.write_text(f.read_text(encoding="utf-8") + "\n- 2026-11-01 activity note\n",
                 encoding="utf-8")
    before = _head(vault)

    # No item_id, for the reason this file names on `test_a_round_that_rewords_the_body_and_description_passes`:
    # an item contract routes the land into the vault REVIEWER, another gate and an
    # un-stubbed grader call. The body rail is what is under test.
    out = V.land(["autonomy/7-gate.md"], "activity note on task 7")

    assert out["ok"] is True, out
    assert _head(vault) != before
    assert "- 2026-11-01 activity note" in f.read_text(encoding="utf-8")


def test_paths_outside_the_graded_shape_are_never_asked_for_a_contract(vault):
    """Clause 5's other half: the rail governs exactly what the pin grades, not the batch.

    A land batch is whatever a round happened to touch. Three shapes in it are not numbered
    task files and must land untouched: an archived task under `autonomy/_archived/`, which
    the corpus glob (`app/autonomy.py:101`, a non-recursive `glob("[0-9]*-*.md")`) never
    reads; a numbered note filed under a different segment; and a SQLite store primary under
    `backlog/data/`. That last one is not a thought experiment — the first draft of this rail
    read bytes to decide whether a path was a task file, and `land`ing a 0x83-first-byte
    binary turned the guard's own `read_text` into a UTF-8 decode error that refused the whole
    round. A guard that cannot state its shape in the file NAME is a guard that reads stores.
    """
    (vault / "autonomy" / "_archived").mkdir(parents=True, exist_ok=True)
    (vault / "autonomy" / "_archived" / "25-retired.md").write_text(
        "---\nid: 25\nstatus: draft\n---\n\n# Retired, and ungraded\n", encoding="utf-8")
    (vault / "backlog" / "2588-note.md").write_text(
        "---\nstatus: done\n---\n\n# A numbered note outside autonomy/\n", encoding="utf-8")
    (vault / "backlog" / "data").mkdir(parents=True, exist_ok=True)
    (vault / "backlog" / "data" / "kg.sqlite").write_bytes(b"\x83SQLite\x00\xff\xfe store")
    before = _head(vault)

    out = V.land(["autonomy/_archived/25-retired.md", "backlog/2588-note.md",
                  "backlog/data/kg.sqlite"], "file three non-tasks")

    assert out["ok"] is True, out
    assert _head(vault) != before


def test_a_dated_report_filed_beside_the_tasks_is_refused_the_way_the_pin_grades_it(vault):
    """The known false refusal, pinned as a refusal rather than wished away.

    `autonomy/2026-10-31-notes.md` is a dated report, not a task — but the pin's glob is
    `[0-9]*-*.md`, so the corpus has always graded it as one and demanded the contract line
    of it too. This rail agrees with the pin rather than quietly diverging from it: same
    shape, same refusal. Narrowing the rail to spare the note would leave the pin demanding
    a line no writer stamps, which is the divergence this item exists to remove. The fix the
    owed check names is renaming the file out of the corpus.
    """
    f = vault / "autonomy" / "2026-10-31-notes.md"
    f.write_text("---\ntype: note\n---\n\n# Notes\n\nProse with no contract line.\n",
                 encoding="utf-8")
    before = _head(vault)

    with pytest.raises(V.VaultRoundError) as exc:
        V.land(["autonomy/2026-10-31-notes.md"], "file a dated note")

    assert "autonomy/2026-10-31-notes.md" in str(exc.value), str(exc.value)[:300]
    assert _head(vault) == before


def test_the_three_lanes_and_the_pin_all_call_the_one_predicate():
    """The rule is one function, and no lane is allowed to hold its own copy of it.

    Asserted off the CODE rather than the prose, in the shape
    `test_the_dispatch_lane_does_not_decide_the_first_arm_itself` beside it already uses:
    for each of the four readers — this route's `task_body_contract_errors`, the
    `vault_write` lane, the `Write`/`Edit` lane and the corpus pin's module — the
    predicate's name must appear, and none of them may mention the constant, the opening
    key, or `with_body_contract`. A lane that names `TASK_BODY_CONTRACT` is comparing
    against the line itself, which is how #1570's grown line slipped past a substring
    test, and a lane that names the opening is deciding for itself what counts as stale.

    This is also the drift rail: the day the predicate's name changes, four nodes go red
    at once instead of three lanes quietly disagreeing about which bodies are legal.
    """
    import ast as _ast
    import inspect as _inspect

    import agent_mcp.builtin_fs as FS
    import agent_mcp.vault as VP
    import tests.test_research_doc_claims as PIN

    readers = {"vault-land": V.task_body_contract_errors,
               "vault_write": VP._autonomy_contract_refusal,
               "Write/Edit": FS._autonomy_contract_denial}
    for label, fn in readers.items():
        names = {n.id for n in _ast.walk(_ast.parse(_inspect.getsource(fn)))
                 if isinstance(n, _ast.Name)}
        attrs = {n.attr for n in _ast.walk(_ast.parse(_inspect.getsource(fn)))
                 if isinstance(n, _ast.Attribute)}
        consts = {c.value for c in _ast.walk(_ast.parse(_inspect.getsource(fn)))
                  if isinstance(c, _ast.Constant) and isinstance(c.value, str)}
        assert "body_contract_violation" in (names | attrs), (
            f"{label} does not call the shared predicate")
        for stolen in ("TASK_BODY_CONTRACT", "_TASK_BODY_CONTRACT_OPENING",
                       "with_body_contract"):
            assert stolen not in names and stolen not in attrs, (
                f"{label} names `{stolen}` in its code — a lane holding its own copy of "
                "the rule is the failure this item exists to end")
        assert not any("This body is documentation" in c for c in consts), (
            f"{label} hardcodes the contract line's text instead of asking the predicate")

    # The pin reads the corpus, so it is graded the weaker way: its module must reach the
    # predicate by name somewhere, which says the guard and the rails cannot drift apart.
    pin_src = _inspect.getsource(PIN)
    assert "body_contract_violation" in pin_src, (
        "the corpus pin stopped calling the predicate the three rails call")


# ── #3545: the orphan-topic-file rail at this door ─────────────────────────
#: The land door's second-half coverage of the rail whose shell half is
#: `tests/test_vault_commit_orphan_topic_refusal.py`. This door is not theoretical:
#: `automod_vault_land` is dispatched into `scripts/automod/vault_round.py`
#: (`agent_mcp/automod.py`), and `agent_mcp/vault.py` has no commit site at all — so a
#: rail that lived only in `vault-commit.sh` would leave the door a round's finalizer
#: and a nightly knowledge write actually use completely open. `871da02a` and
#: `3b962ad7` are vault commits that reached the tree while
#: `scripts/memory/validate_memory_index.py` reported `ok: false`, and of the 29 topic
#: adds under `lloyd/memory/` since 2026-09-25, 12 (41%) landed with no `→ topics/` line
#: in their own commit. A guard on one of two write surfaces is not a guard (#2468).

#: None of these five nodes passes `item_id`, for the reason this file already names at
#: `test_a_round_that_rewords_the_body_and_description_passes`: an item contract routes
#: the land into the vault REVIEWER, which is another gate and an un-stubbed grader call
#: standing in front of the rail under test. The rail's own ledger row carries
#: `item_id: None` and is asserted as such below.

ORPHAN_FRONT_MATTER = ("---\ntype: note\nsegment: lloyd\ntags: [memory]\n"
                       "timestamp: '2026-11-03T00:00:00'\n---\n")


def _topic_note(slug: str) -> str:
    return (ORPHAN_FRONT_MATTER + f"# topics/{slug}\n\n"
            "The detail an index line is supposed to hook. Written by a "
            "knowledge write that forgot the index half.\n")


def test_land_refuses_a_topic_file_it_was_asked_to_commit(vault, capsys):
    """Clause 5: the same add, refused at this door, naming both remedies.

    Nothing under `lloyd/` exists in the scratch vault, so `lloyd/MEMORY.md` has no
    staged blob and nothing links the note — which is the honest reading (`no lines`)
    and the direction that refuses rather than blesses. Both halves of the clause are
    asserted: the raise, and that nothing sits in the index afterwards.
    """
    note = _stage(vault, "lloyd/memory/a-new-rule.md",
                  _topic_note("a-new-rule").encode("utf-8"))
    with pytest.raises(V.VaultRoundError) as e:
        V.land([note], "nightly: knowledge write 2026-11-03")
    msg = str(e.value)
    assert note in msg, msg
    assert "lloyd/MEMORY.md" in msg and "→ topics/a-new-rule" in msg, msg
    assert "Topic file disposition" in msg, msg
    err = capsys.readouterr().err
    assert "ORPHAN TOPIC FILE REFUSED" in err and note in err, err
    assert note not in _head_paths(vault), _head_paths(vault)
    assert note not in _tracked_paths(vault), "a refusal must not leave the add staged"
    assert (vault / note).exists(), "refusing a note into a commit does not delete it"
    ev = _events("vault_land")[-1]
    assert ev["ok"] is False and ev["orphan_topic_refusals"] == [note], ev
    assert ev["reverted"] == [], "the writer's bytes are never checked over"
    assert "item_id" not in ev or ev["item_id"] is None, ev
    assert ev["review"] == "skipped" and "orphan topic file" in ev["review_reason"], ev


def test_land_does_not_restate_the_rule_it_imports_the_shared_matcher(vault):
    """The #3236/#3589 constraint, one matcher module for both doors.

    `vault-commit.sh` is bash and shells out to `scripts/util/orphan_topic_findings.py`;
    this module imports it. Pinned to the same file for the reason
    `test_land_and_the_wrapper_read_one_matcher_module` gives: a second copy of the rule
    is two rulebooks, and the two doors would start disagreeing about what an orphan is.
    """
    assert V.OTF.__file__ == str(
        Path(V.__file__).resolve().parents[1] / "util" / "orphan_topic_findings.py")
    assert V.OTF.TOPIC_DIR == "lloyd/memory"
    assert V.OTF.MEMORY_REL == "lloyd/MEMORY.md"
    assert V.OTF.LEDGER_REL == "lloyd/reviews/memory-md-retired.md"
    # The rule text itself lives in the module: this function's body carries no copy of
    # the link grammar, so a change to `→ topics/` can only ever be made once.
    src = Path(V.__file__).read_text(encoding="utf-8")
    assert src.count("\u2192 topics/") <= src.count("_topic_note("), \
        "the link grammar must not be re-spelled inside vault_round.py"


def test_land_lands_a_note_whose_index_line_it_also_stages(vault):
    """The 17-of-29 healthy pattern, at this door.

    A knowledge write that lands its topic file AND its `lloyd/MEMORY.md` line in the
    same call is the writer this rail must never touch — 17 of the 29 historical adds
    already look exactly like this. Refusing it would be the rail refusing a healthy
    commit, which is what the owed-check's refusal-rate measure exists to catch.
    """
    note = _stage_text(vault, "lloyd/memory/a-new-rule.md", _topic_note("a-new-rule"))
    _stage_text(vault, "lloyd/MEMORY.md",
                "---\ntype: note\nsegment: lloyd\n---\n# Memory\n\n"
                "- [project] **A new rule.** → topics/a-new-rule\n")
    out = V.land([note, "lloyd/MEMORY.md"], "nightly: knowledge write 2026-11-03",
                 )
    assert out["ok"] is True, out
    committed = _head_paths(vault)
    assert note in committed and "lloyd/MEMORY.md" in committed, committed
    assert "orphan_topic_refusals" not in out, out


def test_land_lands_a_ledger_under_memory_that_no_index_line_links(vault):
    """The `*-md-ledger.md` exclusion at the door that appends to ledgers.

    `lloyd/memory/memory-md-ledger.md` is a ledger — `scripts/memory/memory_ledger.py`
    reads it by name and no index line links it — so a rail keyed on `lloyd/memory/*.md`
    alone would refuse the very write this rail's own remedy asks for.
    """
    ledger = _stage_text(vault, "lloyd/memory/memory-md-ledger.md",
                         "---\ntype: note\nsegment: lloyd\n---\n# Ledger\n\n"
                         "- anchor: some-line\n")
    out = V.land([ledger], "nightly: ledger append")
    assert out["ok"] is True, out
    assert ledger in _head_paths(vault), _head_paths(vault)


def test_land_does_not_refuse_a_note_it_did_not_add(vault):
    """Clause 4's scope, at this door too: an orphan already in HEAD is not this land's.

    The topic file is committed unlinked (by this test, standing in for the historical
    adds this rail was filed over), the index line is then removed, and a later land of
    an unrelated note must still succeed. This is what keeps the nightly sweep, which
    lands other writers' state, from freezing on somebody else's file — #2245's
    stranded-snapshot failure mode, and the reason the matcher reads
    `--diff-filter=A` rather than the whole tree.
    """
    note = _stage_text(vault, "lloyd/memory/someone-elses-orphan.md",
                       _topic_note("someone-elses-orphan"))
    index = _stage_text(vault, "lloyd/MEMORY.md",
                        "---\ntype: note\nsegment: lloyd\n---\n# Memory\n\n"
                        "- [project] **Someone else's rule.** → topics/someone-elses-orphan\n")
    assert V.land([note, index], "sweep: with its line",
                  )["ok"] is True
    _stage_text(vault, "lloyd/MEMORY.md",
                "---\ntype: note\nsegment: lloyd\n---\n# Memory\n")
    assert V.land([index], "sweep: unhook it", )["ok"] is True
    assert note in _tracked_paths(vault) and note in _tree_paths(vault)
    other = _stage_text(vault, "knowledge/unrelated.md",
                        "---\ntype: reference\nsegment: knowledge\n---\n# note\n")
    out = V.land([other], "knowledge: an unrelated note")
    assert out["ok"] is True, out
    assert other in _head_paths(vault), _head_paths(vault)
    assert "orphan_topic_refusals" not in out, out


def _tracked_paths(vault):
    return [l for l in git(vault, "ls-files").stdout.splitlines() if l.strip()]


def _tree_paths(vault):
    """What HEAD's TREE holds, not what the last commit touched.

    `_head_paths` above is `git show --name-only`, i.e. one commit's diff — the right
    thing for "did this commit carry that path", the wrong thing for "is that file in
    the vault", which is what a scope test needs once the orphan is two commits back.
    """
    return [l for l in git(vault, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
            if l.strip()]


# ======================================================================================
# #3988 clauses 3 and 4 — a `mixed` land that committed no `~/lloyd` path says so on
# its own row, and that sentence never becomes a shortfall.
#
# #3916's witness commit and #3855's `item_landed` are the two witnesses: a `mixed`
# item's vault land is committable with zero clause verdicts, because `grade_vault`
# abstains on the surface and `_vault_verdict_shortfall` early-returns "" for a
# non-vault surface. Clause 3 makes that visible on the row; clause 4 is the reason it
# must stay a note — a non-empty shortfall refuses the land through the #2263 rail, so
# a note that leaked into that return would have blocked #3916's commit.
# ======================================================================================

#: `review.grade_vault`'s own abstention for this surface, quoted byte for byte from
#: its `if surface and surface != "vault"` return — the sentence #3988 clause 5 forbids
#: changing, so what is graded here is a note sitting BESIDE that reason, not a
#: paraphrase of it.
ABSTENTION_3988 = ("surface is mixed, not vault: the clauses are graded at the code "
                   "gate, not the vault contract")


def _mixed_item(items, item_id: int) -> None:
    write_item(items, item_id, SIX)
    _ev(event="backlog_triage", item_id=item_id, verdict="confirmed", surface="mixed",
        acceptance="x", acceptance_clauses=SIX)


def test_a_mixed_land_that_changed_no_lloyd_path_notes_the_mislabel(vault, items, monkeypatch):
    """#3988 clause 3: the row gains a note naming the mislabel case beside the
    existing abstention. Before this the row said only `surface is mixed, not vault`,
    which cannot distinguish "the code half is coming in a round" from "there is no
    code half and never was" — the reading #3855 needed and did not have."""
    _mixed_item(items, 660)
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", ABSTENTION_3988, []))
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "mixed-half.md").write_text("# mixed half\n")
    out = V.land(["memory/mixed-half.md"], "mixed half (#660)", item_id=660)
    assert out["ok"] is True, out["errors"]
    row = _rows("vault_review", 660)[-1]
    assert row["kind"] == "skipped" and row["blocking"] is False
    assert row["review_reason"].startswith(ABSTENTION_3988), \
        "the abstention is kept verbatim; the note is appended beside it"
    assert "MISLABEL WATCH" in row["review_reason"]
    assert "no path under ~/lloyd" in row["review_reason"]
    assert "MISLABEL WATCH" in row["mixed_no_code"]
    assert "#2263" in row["mixed_no_code"], \
        "the note has to say for itself that it is not a verdict, or the next reader " \
        "reads it as one and wonders why the land went through"


def test_a_mixed_land_with_a_gated_round_does_not_cry_mislabel(vault, items, monkeypatch):
    """The same measured fact, the second reading. #3988's own triage measured 214
    items whose newest `vault_review` says `surface is mixed`, and 4 of them with no
    gate row — so the accusation belongs to 4 items and not to 210, and a note that
    called every abstaining mixed land a mislabel would be believed by nobody when
    #3855's shape came back. The row still records that this land carried no code
    half; it does not accuse, because a gated round naming the item answers it."""
    _mixed_item(items, 663)
    S.append_event({"event": "round_start", "item_id": 663, "round_id": "SM_20261109_000000"})
    S.append_event({"event": "gate", "round_id": "SM_20261109_000000", "rung": "tests",
                    "ok": True})
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", ABSTENTION_3988, []))
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "mixed-gated.md").write_text("# mixed half, code gated\n")
    out = V.land(["memory/mixed-gated.md"], "mixed half (#663)", item_id=663)
    assert out["ok"] is True, out["errors"]
    note = _rows("vault_review", 663)[-1]["mixed_no_code"]
    assert note.startswith("NO CODE HALF IN THIS LAND"), note
    assert "MISLABEL WATCH" not in note


def test_a_vault_surface_land_writes_no_mislabel_note(vault, items, monkeypatch):
    """The note is about a label that promised a code half. A `vault` item's land
    changing no `~/lloyd` path is exactly what it said on the tin, so a note there
    would be noise on the commonest row in this file."""
    write_item(items, 661, SIX)
    _ev(event="backlog_triage", item_id=661, verdict="confirmed", surface="vault",
        acceptance="x", acceptance_clauses=SIX)
    monkeypatch.setattr(V, "GRADER", lambda **kw: (
        "pass", "", [{"clause": i, "verdict": "met"} for i in range(1, 7)]))
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "vault-half.md").write_text("# a vault half\n")
    out = V.land(["memory/vault-half.md"], "vault half (#661)", item_id=661)
    assert out["ok"] is True, out["errors"]
    row = _rows("vault_review", 661)[-1]
    assert "mixed_no_code" not in row, "this label never promised a code half"


def test_the_mislabel_note_never_becomes_a_verdict_shortfall(vault, items, monkeypatch):
    """#3988 clause 4: the note is a row note and nothing else. This land is already
    ON its second attempt, which is where the #2263 shortfall is computed at all — so
    if the note ever reached that return, this is the land that would be refused, and
    it is the shape of #3916's witness commit."""
    _mixed_item(items, 662)
    monkeypatch.setattr(V, "GRADER", lambda **kw: ("skipped", ABSTENTION_3988, []))
    S.append_event({"event": "vault_review", "item_id": 662, "kind": "retry", "blocking": True})
    (vault / "memory").mkdir(exist_ok=True)
    (vault / "memory" / "mixed-note.md").write_text("# mixed half, attempt 2\n")
    out = V.land(["memory/mixed-note.md"], "mixed half, attempt 2 (#662)", item_id=662)
    assert out["ok"] is True, out["errors"]
    assert out["review"] == "skipped"
    assert _rows("vault_land", 662)[-1]["ok"] is True, "the #2263 rail refused a mixed land"
    row = _rows("vault_review", 662)[-1]
    assert "MISLABEL WATCH" in row["mixed_no_code"]
    assert row["verdict_shortfall"] == "", row
    # The return itself, read directly: the abstention with no clause rows and no
    # landing clauses is the exact input this item's mixed land hands the gate.
    assert V._vault_verdict_shortfall(662, "skipped", [], []) == ""


# ── #4069: the skill clock-literal rail at this door, over EVERY .md under skills/ ──
#
# `scripts/util/vault-commit.sh` has refused a commit whose OWN added lines put a
# wrong-zone clock into a skill template since #3881, and this door — `land()`, which
# has its own `git add` and its own `git commit` and never calls that wrapper — has not.
# The land rail's clock check, `skill_timezone_errors`, selects
# `p.startswith("skills/") and p.endswith("/SKILL.md")`, so a detail file inside a skill
# directory never reaches it. Measured at the base of this round: `skill_timezone_errors`
# given the path of a detail file that carries a live violation returns `[]`, and
# `git log -S'skill_timezone_findings' -- scripts/automod/vault_round.py` returns 0
# commits, so no round had ever put the diff-relative matcher behind this door. What made
# the gap worth a module was one violation, in 294 `.md` files under `skills/` (dot-dirs
# excluded, measured 2026-11-11): a local-day subject in a detail file of
# `nightly-reflection-knowledge-write`. A detail file was then invisible three times over —
# to this door, to the reporting copy of the rule in `tests/test_skill_timezone_literals.py`
# as it stood before #4516 widened that file's corpus scans to each active skill's whole
# folder, and to the vault git hook (whose one `pre-commit` filters `knowledge/*.md` and
# reads only the front-matter `type`). A guard on one of two write surfaces is not a guard
# (#2468). #4516 swept the violation and closed the reporting copy's half; this door is the
# half that speaks at commit time rather than on a nightly, and it is still the one that
# needs the matcher below.
#
# Widening `skill_timezone_errors` to detail files is what the #3881 owed-check ruling
# forbade while that violation sat inside a file the nightly commits every cycle — it is a
# whole-body scan, so it would have refused every round touching it. That fact is now swept,
# which leaves the prohibition resting on shape alone; the ruling is where it gets revisited,
# not this comment. Diff-relativity is the shape this door can take either way, and
# `scripts/util/skill_timezone_findings.py` is already that shape and already runs at
# the other door: one rule, both doors, exactly as `SCF` (#3236), `LSF` (#3589) and `OTF`
# (#3545) are read here.

#: The violating line as the vault really carried it, in
#: `skills/nightly-reflection-knowledge-write/step-1-and-commit-detail.md` — a
#: `vault-commit.sh` subject interpolated with a LOCAL `date`. #4516 swept that copy to the
#: UTC twin below, so what this fixture is now guards is a recurrence: the mutation the rail
#: must refuse if any future commit writes those two letters back, which is why the string
#: outlives the line it was copied from.
CLOCK_BAD = ('LLOYD_JOB=nightly-reflection-knowledge-write '
             '~/lloyd/scripts/util/vault-commit.sh '
             '"nightly: knowledge write $(date +%Y-%m-%d)" -- memory/ lloyd/')

#: The same line with the two letters the fix adds. Only the flag differs, so a rail
#: that cannot tell the two apart cannot survive these nodes.
CLOCK_GOOD = CLOCK_BAD.replace("$(date +%Y-%m-%d)", "$(date -u +%Y-%m-%d)")

#: Body of a skill detail file for these nodes. `CLOCK_BAD` sits at line 9 — a number no
#: assertion hard-codes, because each one computes it from this body.
def _detail_body(clock_line: str | None, intro: str = "Prose the writer may land.") -> str:
    lines = ["---", "name: foo", "type: note", "---", "# Step 1", "", intro, ""]
    if clock_line is not None:
        lines.append(clock_line)
    return "\n".join(lines) + "\n"


def _line_of(body: str, needle: str) -> int:
    """The 1-based line a needle sits on in `body` — asserted, never assumed."""
    hits = [i + 1 for i, ln in enumerate(body.split("\n")) if needle in ln]
    assert len(hits) == 1, (needle, hits)
    return hits[0]


def test_land_refuses_a_clock_literal_it_added_to_a_skill_detail_file(vault, capsys):
    """#4069 clause 1: the same class, refused at this door, naming what to edit.

    The detail file is new in this land, so every line in it is this commit's doing.
    Two things are asserted before the raise, because both are the hole: the land rail's
    own whole-body scan answers `[]` for this path (its selector is `*/SKILL.md`, which
    is the asymmetry #3881 recorded and could not close from the bash side), and the file
    is not in `skills/*/SKILL.md` at all. After the raise: the refusal names the path,
    the line number inside that file, and the UTC spelling that fixes it; the path is out
    of the index, because `git commit` commits the index and a refused line left there
    becomes the NEXT landing's line (#3545's reasoning); the bytes stay on disk; and the
    ledger row says so with `ok: false`.
    """
    body = _detail_body(CLOCK_BAD)
    bad_line = _line_of(body, CLOCK_BAD)
    detail = _stage_text(vault, "skills/foo/step-1-and-commit-detail.md", body)
    assert V.skill_timezone_errors([detail]) == [], \
        "the whole-body rail judging a detail file would be the #3881 ruling broken"

    with pytest.raises(V.VaultRoundError) as e:
        V.land([detail], "nightly: knowledge write 2026-11-11")
    msg = str(e.value)
    assert detail in msg and f"line {bad_line}" in msg, msg
    assert "$(date -u +" in msg, "a refusal that cannot name the remedy is not actionable"
    err = capsys.readouterr().err
    assert "SKILL CLOCK LITERAL REFUSED" in err and detail in err, err

    assert detail not in _tracked_paths(vault), "a refusal must not leave the line staged"
    assert CLOCK_BAD in (vault / detail).read_text(encoding="utf-8"), \
        "refusing a line into a commit does not delete the writer's bytes"
    ev = _events("vault_land")[-1]
    assert ev["ok"] is False and ev["skill_clock_refusals"] == [detail], ev
    assert ev["errors"] and "SKILL CLOCK LITERAL REFUSED" in ev["errors"][0], ev
    assert ev["reverted"] == [], "the writer's bytes are never checked over"
    assert ev["review"] == "skipped" and "clock literal" in ev["review_reason"], ev


def test_land_commits_a_detail_file_it_rewords_around_an_older_clock_literal(vault):
    """#4069 clause 2, the anti-wedge: a pre-image line is context, not this land's doing.

    The violation enters through another door — a plain commit, which is how the live
    one got in — and this land rewords a DIFFERENT line of the same file. That is exactly
    the round the #3881 ruling says a whole-body widening would refuse, and it is the
    nightly's own shape: `nightly-reflection-knowledge-write` edits that file every night
    it runs, so a rail that refused it would freeze the writer that maintains the skills
    tree on somebody else's line (#2245's stranded-snapshot failure mode). The commit must
    go through AND the untouched violating line must still be in the file afterwards: a
    rail that "fixed" it by rewriting the body would be a door editing prose it was not
    asked to edit.
    """
    rel = "skills/foo/step-1-and-commit-detail.md"
    plant = _detail_body(CLOCK_BAD)
    (vault / rel).write_text(plant, encoding="utf-8")
    _rc_commit(vault, "plant a pre-image violation through another door")

    reworded = plant.replace("Prose the writer may land.",
                             "Prose the writer REWORDED in this land.")
    (vault / rel).write_text(reworded, encoding="utf-8")
    out = V.land([rel], "reword the intro of a skill detail file")

    assert out["ok"] is True, out["errors"]
    assert rel in _head_paths(vault), _head_paths(vault)
    assert CLOCK_BAD in (vault / rel).read_text(encoding="utf-8"), \
        "the rail must leave a line it did not write exactly as it found it"
    assert "REWORDED" in (vault / rel).read_text(encoding="utf-8")
    assert _events("vault_land")[-1]["ok"] is True, _events("vault_land")[-1]


def test_land_lands_a_skill_detail_file_whose_clock_line_is_utc(vault):
    """The healthy twin of clause 1's node: two characters, and the land goes through.

    `CLOCK_GOOD` differs from `CLOCK_BAD` only by `-u`, so a rail that refused it would be
    refusing the fix the rule itself prescribes — and the vault fix owed on #4069 clause 4
    is precisely that edit to `step-1-and-commit-detail.md:110`. If this node ever fails,
    the vault half of the item cannot land either.
    """
    detail = _stage_text(vault, "skills/foo/step-1-and-commit-detail.md",
                         _detail_body(CLOCK_GOOD))
    out = V.land([detail], "nightly: knowledge write 2026-11-11 (UTC subject)")

    assert out["ok"] is True, out["errors"]
    assert detail in _head_paths(vault), _head_paths(vault)
    assert _events("vault_land")[-1]["ok"] is True, _events("vault_land")[-1]


def test_land_still_refuses_a_clock_line_a_skill_body_holds_outside_its_diff(vault):
    """#4069 clause 3, at this door: the whole-body rail is untouched and still first.

    `CLOCK_BAD` is planted by a plain commit and this land rewords an UNRELATED line of
    the same `SKILL.md`, so the violating line is not in this diff at all. `land()` must
    still refuse it, by the whole-body rail and in that rail's words
    (`skill_timezone_errors` prefixes `skill clock literal:`) — not by the new
    diff-relative one, whose text is `SKILL CLOCK LITERAL REFUSED` and which is asserted
    absent. That ordering is the proof nothing was weakened or replaced: the pre-existing
    line is refused here because a SKILL.md is whole-body-governed, and the same line in a
    detail file is not, which is the asymmetry the #3881 ruling keeps until line 110 is
    fixed.
    """
    rel = "skills/foo/SKILL.md"
    # The live shape, which the rule flags; `### Session 09:14 PDT` would NOT, because the
    # rule wants a displayed-time TOKEN beside the abbreviation, and a fixture planted with
    # an unflagged line makes this node pass by never having had anything to refuse.
    plant = f"---\nname: foo\n---\n# foo\n\n{CLOCK_BAD}\n"
    (vault / rel).write_text(plant, encoding="utf-8")
    _rc_commit(vault, "plant a whole-body violation in a SKILL.md")

    (vault / rel).write_text(plant.replace("# foo\n", "# foo (reworded here)\n"),
                            encoding="utf-8")
    with pytest.raises(V.VaultRoundError) as e:
        V.land([rel], "reword a heading beside an old clock line")
    msg = str(e.value)
    assert rel in msg and "skill clock literal" in msg, msg
    assert "SKILL CLOCK LITERAL REFUSED" not in msg, \
        "the diff-relative rung must not be what answers a whole-body violation"


# ── #5082: the three SIBLING unread rungs, booked the way #5046 booked the strand ──
#
# Each WHY below is that matcher's OWN wording, copied from the string it builds on its
# unread arm — `unrowed-add census unavailable:` at ledger_strand_findings.py:618,
# `orphan topic-file check unavailable:` at orphan_topic_findings.py:388, and the clock
# line this file has pinned since #4069 — because the value these tests demand is the
# matcher's sentence verbatim, not one invented here for the assertion to match.
CENSUS_UNREAD_WHY = ("unrowed-add census unavailable: sqlite3.OperationalError: no such "
                     "column: disposed_at")
ORPHAN_UNREAD_WHY = ("orphan topic-file check unavailable: ImportError: cannot import "
                     "name 'index_bounds_apply' from 'app.memory_ceiling'")
CLOCK_UNREAD_WHY = ("skill clock-literal check unavailable: no rule module at "
                    "/nonexistent/scripts/skill_timezone.py")


def test_land_commits_and_says_so_when_the_clock_check_cannot_look(vault, capsys,
                                                                   monkeypatch):
    """#4069 clause 5, widened by #5082 clause 4: an unread check is neither a pass nor a
    wedge, and since #5082 it is also no longer only a terminal fact.

    `skill_timezone_findings.findings` answers the triple `(records, lines, why_unread)`,
    and a non-empty `why_unread` means it did not run at all — the matcher's own exit-code
    policy is 3, never 0 and never 1, because a 1 from a crash would refuse every commit
    and a 0 from a blind check would look exactly like a clean vault. This door takes the
    same polarity in the other direction: it COMMITS (a landing that cannot land because
    its instrument is missing is the failure mode `SCF`/`LSF`/`OTF` each document for
    themselves) and it says so out loud on stderr, so the next reader cannot file the
    silence as a clean scan.

    #5082 adds the durable half to this same run rather than paralleling it, because this
    node is where the stderr witness was already pinned: the line must survive verbatim
    BESIDE the new key. The other three matchers are patched to a clean read here so the
    key that appears is this rung's and the two sibling keys are provably absent.
    """
    monkeypatch.setattr(V.STF, "findings", lambda _v: ([], [], CLOCK_UNREAD_WHY))
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], ""))
    monkeypatch.setattr(V.LSF, "census_report", lambda _v: ("", ""))
    monkeypatch.setattr(V.OTF, "findings", lambda _v: ([], [], ""))
    detail = _stage_text(vault, "skills/foo/step-1-and-commit-detail.md",
                         _detail_body(CLOCK_GOOD))
    out = V.land([detail], "add a clean skill detail file with an unread clock check")

    assert out["ok"] is True, out["errors"]
    assert detail in _head_paths(vault), _head_paths(vault)
    err = capsys.readouterr().err
    assert f"vault_round.py: {CLOCK_UNREAD_WHY} — landing without it" in err, err
    assert "clock-literal check unavailable" in err, err
    assert "landing without it" in err, \
        "an unread check must never be laundered into a clean zero"
    row = _events("vault_land")[-1]
    assert row["ok"] is True, row
    assert row["clock_check_unavailable"] == CLOCK_UNREAD_WHY, row
    assert out["clock_check_unavailable"] == CLOCK_UNREAD_WHY, out
    assert "census_check_unavailable" not in row and "orphan_check_unavailable" not in row, (
        "one blind rung must not book its siblings as blind too: " + json.dumps(row))


# ── #4155: a round may not ADD or WIDEN a task's `grants:` block ─────────────
#
# The dispatch-field rail above holds seven fields on this route and `grants` is not
# one of them — correctly, since declaring a grant dispatches nothing. What it does
# instead is worth more: `app/autonomy.py` calls `sync_task_grants` unconditionally
# before every run, so a block committed here becomes a live `authority_grants` row
# scoped `autonomy-task:<id>`, and the tool such a row pays for can move
# `preferred_hours`, which this same route may not. The route ran: vault `60b3f2c3`
# (2026-10-23, #3193) added a five-line block to eight task files — `autonomy/38, 47,
# 53, 54, 74, 78, 83, 86` — and `workers.db` holds the eight rows it minted plus row
# 1, `autonomy-task:40` on `autonomy_write_task`, the field-moving tool.
#
# The eight licensed jobs are also this rail's accept side: their files are rewritten
# by `_update_task_field` and `_write_run_record` through `yaml.dump` on every status
# and `failure_count` write, so a block that PARSES equal to HEAD's must land here or
# eight nightly jobs stop landing the day this ships. That is why the comparison below
# is on parsed values in one helper (clause 3's yaml.dump variant is not decoration —
# it is what the scheduler actually writes), and why #2313's withdrawal pass, which is
# a round DELETING a block, has to land too.

LICENSED_HEAD = (
    "---\nid: 1\nstatus: up_next\n"
    "grants:\n"
    "-   tool: automod_vault_land\n"
    "    expires_at: 2027-01-31\n"
    "    issued_by: alan\n"
    "---\n\n" + CONTRACT + "\n\n# task\n")
ONE_GRANT = [{"tool": "automod_vault_land", "expires_at": "2027-01-31",
              "issued_by": "alan"}]


def _task_at_head(vault, text: str) -> str:
    """Put `text` on `autonomy/1-task.md` and commit it, so it is the lane's HEAD."""
    (vault / TASK_REL).write_text(text, encoding="utf-8")
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "what the lane must compare against")
    return text


def _task_with(fm_extra: str = "", body: str = "# task\n") -> str:
    return (f"---\nid: 1\nstatus: up_next\n{fm_extra}---\n\n{CONTRACT}\n\n{body}")


def grants_fm(entries) -> str:
    """Front-matter lines for a `grants:` block, in the shape vault `60b3f2c3` wrote.

    Unquoted `expires_at` on purpose: that is what the real eight files hold, and
    PyYAML hands back a `date` for it where a `yaml.dump` of the same instant hands back
    a quoted `str` — the byte difference the accept side of this rail is built on.
    """
    lines = ["grants:"]
    for e in entries:
        lines.append(f"-   tool: {e['tool']}\n"
                     f"    expires_at: {e['expires_at']}\n"
                     f"    issued_by: {e['issued_by']}")
        if e.get("quota") is not None:
            lines.append(f"    quota: {e['quota']}")
    return "\n".join(lines) + "\n"


def _grants_error(errors: list) -> str:
    hits = [e for e in errors if "grants" in e]
    assert hits, f"no refusal naming the `grants` key in: {errors}"
    return hits[0]


def test_a_round_that_adds_a_grants_block_to_a_task_file_is_refused(vault):
    """Clause 1, the add half: HEAD declares nothing, the diff declares a licence.

    Asserted through `land()` as well as `validate()`: the item's acceptance is that a
    ROUND is refused, and a predicate that only spoke to `validate()` would let
    `land()`'s own call commit the licence anyway — which is how `60b3f2c3` happened.
    """
    (vault / TASK_REL).write_text(_task_with(grants_fm(ONE_GRANT)), encoding="utf-8")

    error = _grants_error(V.validate([TASK_REL])[0])
    assert TASK_REL in error, error
    assert "autonomy-task:1" in error, \
        "the refusal has to name the scope the row lands under: " + error
    assert "grant_create" in error and "human" in error.lower(), \
        "a refusal that names no way out reads as a bug in the rail: " + error

    # `land()` speaks by raising, and the ledger row is what records it: a node that
    # asserted only on `validate()` would pass against a `land()` that committed anyway,
    # which is precisely how `60b3f2c3` got its eight rows.
    with pytest.raises(V.VaultRoundError, match="grants"):
        V.land([TASK_REL], "license the task", item_id=4155)
    row = _events("vault_land")[-1]
    assert row["ok"] is False and any("grants" in e for e in row["errors"]), row
    assert git(vault, "show", f"HEAD:{TASK_REL}").stdout == SEED_TASK_TEXT, \
        "a refused land must not commit the licence"


def test_a_round_that_widens_an_existing_grants_block_is_refused_entry_by_entry(vault):
    """Clause 1, the widen half: four ways in, and the refusal names which one.

    The three ways the item lists — an added entry, a changed tool, an expiry pushed
    later — plus `quota`, which is the fourth and the one that reads innocently: a
    declared quota is a LIFETIME cap because a spent one suppresses every later
    re-mint whatever the file says next (`app/harness/policy.py`, the `sync_task_grants`
    docstring), so it is refused in both directions while `expires_at` is refused only
    forward. A refusal that said only "`grants` changed" would leave the caller guessing
    which line to re-word, which is the failure the dispatch rail's per-field messages
    exist to prevent.
    """
    _task_at_head(vault, LICENSED_HEAD)
    cases = [
        ("a second entry added",
         _task_with(grants_fm([ONE_GRANT[0],
                               {"tool": "autonomy_write_task",
                                "expires_at": "2026-12-31", "issued_by": "alan"}])),
         "added"),
        ("the tool of the existing entry swapped",
         _task_with(grants_fm([{"tool": "autonomy_write_task",
                                "expires_at": "2027-01-31", "issued_by": "alan"}])),
         "added"),
        ("the expiry pushed later",
         _task_with(grants_fm([{"tool": "automod_vault_land",
                                "expires_at": "2027-02-28", "issued_by": "alan"}])),
         "expires_at"),
        ("a quota declared",
         _task_with(grants_fm([dict(ONE_GRANT[0], quota=3)])),
         "quota"),
    ]
    for label, text, expected in cases:
        (vault / TASK_REL).write_text(text, encoding="utf-8")
        error = _grants_error(V.validate([TASK_REL])[0])
        assert expected in error, f"{label}: {error}"
        assert "autonomy-task:1" in error, f"{label}: {error}"


def test_a_created_task_file_carrying_a_grants_block_is_refused_whatever_status_says(vault):
    """Clause 2: the create arm, and it is asked BEFORE any first-arm exemption.

    The file is not at HEAD at all, so there is no block to diff and the create arm is
    the only thing that can answer. Its `status` is `draft` in the first half — no
    first-arm exemption is even in play — and `up_next` in the second, where the
    arming refusal must ALSO appear: both doors are in the same gate, so a round that
    both arms itself and licenses itself is told both, and neither is decided by a rule
    that reads `status` alone.
    """
    rel = "autonomy/7-new.md"
    assert git(vault, "cat-file", "-e", f"HEAD:{rel}").returncode != 0, rel

    (vault / rel).write_text(
        "---\nid: 7\nstatus: draft\n"
        "grants:\n-   tool: automod_vault_land\n    expires_at: 2027-01-31\n"
        "    issued_by: alan\n---\n\n" + CONTRACT + "\n\n# new task\n", encoding="utf-8")
    error = _grants_error(V.validate([rel])[0])
    assert "created" in error and rel in error, error

    (vault / rel).write_text(
        "---\nid: 7\nstatus: up_next\n"
        "grants:\n-   tool: automod_vault_land\n    expires_at: 2027-01-31\n"
        "    issued_by: alan\n---\n\n" + CONTRACT + "\n\n# new task\n", encoding="utf-8")
    errors = V.validate([rel])[0]
    error = _grants_error(errors)
    assert "created" in error, errors
    assert any("status" in e and "arms a task" in e for e in errors), \
        "the grants arm must not swallow the arming refusal: " + str(errors)

    (vault / rel).write_text(
        "---\nid: 7\nstatus: draft\n---\n\n" + CONTRACT + "\n\n# new task\n",
        encoding="utf-8")
    assert not any("grants" in e for e in V.validate([rel])[0]), \
        "a new task that declares NO grant is the hand-down shape and must land"


def test_a_block_that_only_requotes_or_narrows_keeps_landing(vault):
    """Clause 3: the eight licensed jobs, and #2313's withdrawal, both still land.

    Four accept shapes, all on the same HEAD: the scheduler's own `yaml.dump`
    re-emission of the block (key order, quoting and the `expires_at` type all differ,
    the parsed value does not — `2027-01-31` unquoted is a `date` to PyYAML and a
    `str` after a dump of the same instant, which is why equality runs through
    `_parse_expiry` and not through bytes); a body and `description` edit beside an
    unchanged block; one of two entries removed; and the whole block deleted. The last
    is #2313's withdrawal pass, and a lane that refused it would make a revocation
    undeletable — the asymmetry is the design, not an oversight.
    """
    _task_at_head(vault, LICENSED_HEAD)
    two = [ONE_GRANT[0], {"tool": "autonomy_write_task", "expires_at": "2026-12-31",
                          "issued_by": "alan"}]
    dumped = ("---\n"
              + __import__("yaml").dump({"id": 1, "status": "up_next",
                                         "grants": ONE_GRANT}, sort_keys=True)
              + "---\n\n" + CONTRACT + "\n\n# task, retitled by its own job\n")
    accepts = [
        ("yaml.dump re-emission of the same block", dumped),
        ("body edited, block quoted differently",
         _task_with('grants: [{tool: "automod_vault_land", expires_at: 2027-01-31,\n'
                    '            issued_by: "alan"}]\n', "# task, with a new Activity Log\n")),
        ("one of two entries removed", _task_with(grants_fm([two[0]]))),
        ("the expiry pulled earlier by its owner",
         _task_with(grants_fm([{"tool": "automod_vault_land",
                                "expires_at": "2026-12-31", "issued_by": "alan"}]))),
        ("the whole block deleted (#2313's withdrawal)", _task_with()),
    ]
    for label, text in accepts:
        (vault / TASK_REL).write_text(text, encoding="utf-8")
        assert V.validate([TASK_REL])[0] == [], f"{label}: {V.validate([TASK_REL])[0]}"

    # No `item_id`: passing one sends the batch to the vault review grader, which this
    # suite refuses to stub from a node whose subject is the accept side of a predicate.
    out = V.land([TASK_REL], "withdraw the licence")
    assert out["ok"] is True, out
    assert "grants" not in git(vault, "show", f"HEAD:{TASK_REL}").stdout


def test_the_round_lane_asks_the_shared_grants_predicate_and_restates_none_of_it():
    """Clause 4's no-restatement rail, for the lane that has the least excuse.

    AST, with comments and the docstring stripped: `ast.walk` visits nodes, not prose,
    so the module's own account of the escalation cannot trip this — only CODE can. The
    drift is always one lane quietly re-adding a condition: `expires_at` back into an
    `if`, an `ack` parameter to satisfy a caller, a `first_arm_allowed` exemption
    borrowed from the dispatch rail because it happens to be in scope. All four live in
    `app/harness/policy.py`, and this route is refused a copy.
    """
    import ast
    import inspect as _inspect

    src = _inspect.getsource(V.grants_widening_errors)
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "grants_widening_errors")
    # Cut the docstring by LINE, not by editing the tree: `ast.get_source_segment` slices
    # the text it is handed, so blanking the docstring node in the AST removes nothing and
    # the rail would be grading this file's prose about the escalation. Prose and comments
    # are out; code is what must not name a condition the predicate owns.
    first_code = (fn.body[0].end_lineno if isinstance(fn.body[0], ast.Expr)
                  and isinstance(fn.body[0].value, ast.Constant) else fn.body[0].lineno) - 1
    body = "\n".join(l.split("#")[0] for l in src.splitlines()[first_code:])

    imported = {a.name
                for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)
                and n.module == "app.harness.policy" for a in n.names}
    assert {"GRANTS_CREATE_REASON", "create_declares_grants",
            "grants_rail_refusal", "grants_widenings"} <= imported, sorted(imported)
    for banned in ("issued_by", "expires_at", "quota", "predicate",
                   "first_arm_allowed", "create_arms_a_task", "ack"):
        assert banned not in body, \
            f"the round lane is restating part of the rule: {banned}"
    assert "grants_rail_refusal(" in body, \
        "the sentence the caller reads is policy's, not this lane's"


def test_the_eight_licensed_jobs_and_the_commit_that_licensed_them_are_the_proofs():
    """Clause 3 and clause 1 self-attested, on the real vault rather than a fixture.

    Two measurements, both over files this round does not own:

    ADD side — vault `60b3f2c3` (2026-10-23, #3193) is the escalation this rail exists for:
    it added one `grants:` block to each of eight task files. Replaying that commit's own
    before-and-after front matter through the predicate must refuse all eight. If it does
    not, the rail does not close the hole it names, whatever the fixture above says.

    ACCEPT side — every task file in the live vault that carries a block, re-emitted the
    way `app/autonomy.py` re-emits it (`_update_task_field` and `_write_run_record` dump
    the whole front matter with `yaml.dump` on every status and `failure_count` write). The
    predicate must find nothing wrong with a file compared to a re-emission of ITSELF. That
    is written as an invariant over whatever files exist rather than as eight paths with
    pinned contents, so it stays true when a human legitimately edits a licence and still
    catches the one failure that matters: a normalisation that reads a re-quote as a
    widening, which would stop those eight jobs the day this ships.
    """
    import subprocess
    import yaml as _yaml

    from app.harness.policy import front_matter_map, grants_widenings

    vault = Path.home() / "obsidian"
    if not (vault / "autonomy").is_dir():
        pytest.skip(f"no vault checkout at {vault} to measure")

    def git_vault(*args):
        return subprocess.run(("git", "-C", str(vault)) + args,
                              capture_output=True, text=True)

    carrying = []
    for path in sorted((vault / "autonomy").glob("[0-9]*-*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        fm = front_matter_map(text)
        if isinstance((fm or {}).get("grants"), list):
            carrying.append((path, fm, text))
    assert carrying, (
        "this node's accept half measures the live licences — eight task files were "
        "licensed at vault 60b3f2c3, so an empty list means the vault was not readable, "
        "not that nothing needed checking")

    for path, fm, text in carrying:
        dumped = ("---\n" + _yaml.dump(dict(fm), sort_keys=True, width=10 ** 6)
                  + "---\n\n" + text.split("---", 2)[-1])
        re_emitted = front_matter_map(dumped)
        assert re_emitted.get("grants") is not None, \
            f"{path.name}: the re-emission lost the block, so this proves nothing"
        widens = grants_widenings(fm, re_emitted)
        assert widens == [], (
            f"{path.name}: a scheduler's own re-write of its licence reads as a widening "
            f"— {widens}. Those {len(carrying)} jobs would stop landing the day this rail "
            "ships.")

    show = git_vault("show", "--format=%H", "60b3f2c3")
    if show.returncode != 0:
        pytest.skip("vault commit 60b3f2c3 is not in this checkout to replay")
    changed = git_vault("show", "--name-only", "--format=",
                        "60b3f2c3").stdout.split("\n")
    touched = [p for p in changed if p.startswith("autonomy/")]
    assert len(touched) == 8, touched
    replayed = 0
    for rel in touched:
        new_blob = git_vault("show", f"60b3f2c3:{rel}")
        old_blob = git_vault("show", f"60b3f2c3^:{rel}")
        assert new_blob.returncode == 0 and old_blob.returncode == 0, rel
        widens = grants_widenings(front_matter_map(old_blob.stdout),
                                  front_matter_map(new_blob.stdout))
        assert widens, f"{rel}: the commit that minted eight rows now reads as no change"
        replayed += 1
    assert replayed == 8, replayed


def _starved_row(seconds: float, *, ran: bool = False) -> dict:
    """A `vault_land` row of the shape a queue-starved probe writes (#4408).

    `guards.seconds` is the seconds the probe spent QUEUING and then giving up — the row
    is `skipped`, `ok: true`, and it carries either no `candidate` at all or one with
    `ran: 0`. Both are the shapes the 59 rows of 2026-11-12..2026-11-24 come in, and both
    must be EXCLUDED from the hold derivation: a row that never held the lock measured no
    hold, and since #3718 such a row reports `seconds` ≈ the whole ceiling it just failed
    to reach, so counting it would raise the next probe's queue by this probe's
    starvation.
    """
    guards: dict = {"state": "skipped", "refuse": False, "seconds": seconds,
                    "reason": "the gate's tests lock stayed busy for the whole queue: "
                              "canned: tests lock held by gate-SM_TEST"}
    if ran:
        guards["candidate"] = {"ran": 0, "failed": 0, "seconds": seconds, "files": 1}
    return {"event": "vault_land", "created_at": "2026-11-20T00:00:00Z",
            "ok": True, "guards": guards}


def test_the_tests_lock_queue_is_ceilied_by_the_longest_measured_hold(
        tmp_path, monkeypatch):
    """#4408 clauses 2 and 3: the queue's ceiling is derived from the hold it must
    outlast, floored at the 300.0 s constant, capped at the gate's own 2400.0 s.

    The number being derived is the longest hold a probe has been OBSERVED to keep, and
    the winners have been reporting it all along: the lock is taken before the vault is
    mirrored and released in the `finally`, so a winning probe's `guards.seconds` IS the
    hold. Measured over the merged ledger for `event == "vault_land"` with
    `created_at[:10] >= "2026-11-12"`, the 69 rows whose probe launched a draw
    (`guards.candidate.ran > 0`) read median 900.0 s and max 1112.6 s, 68 of the 69 above
    the 300.0 s the queue was allowed — while the longest wait that ever ACROSS that
    window acquired the slot is 212.5 s and no row has ever exceeded 290 s. The constant
    was therefore never the thing that bounded a contention; it was the thing that lost
    every one of them, and 59 lands committed `ok: true` on zero test draws as a result.

    Each arm below pins the figure where it is actually used — the number handed to
    `state.Lock.acquire_wait` — through the same `_tail_rows` reader and the same
    `LEDGER_TAIL_BYTES` width `probe_budget` already reads, so one ledger format sizes
    both the queue and the working budget.

    The semantic change from #2743 is in the LAST leg: an explicit ask used to be
    clamped by `PROBE_QUEUE_MAX_WAIT_S` itself, so the constant capped every queue. Now
    the constant is only the floor, and an ask can no longer widen past the DERIVED
    ceiling — which is the same protection in the other direction.
    """
    import scripts.automod.state as ST
    from scripts.automod.gate import Gate

    assert VG.PROBE_QUEUE_MAX_WAIT_S == 300.0, VG.PROBE_QUEUE_MAX_WAIT_S
    assert Gate.SERIAL_MAX_WAIT == 2400.0, Gate.SERIAL_MAX_WAIT

    applied: list[float] = []

    class _RecordingLock:
        def __init__(self, path, owner=""):
            self.path, self.owner = path, owner

        def acquire_wait(self, max_wait, poll=None):
            applied.append(float(max_wait))
            raise ST.LockHeld("canned: tests lock held by gate-SM_TEST")

        def release(self) -> None:
            pass

    monkeypatch.setattr(ST, "Lock", _RecordingLock)
    missing = tmp_path / "no-hold-ledger-here.jsonl"

    def _ask(rows=None, ledger=None, max_wait_s=None):
        """What `acquire_wait` is told to hold out for, over this ledger.

        `max_wait_s=None` is the production call — `agreement` passes no ask — so what
        comes back is the derived ceiling itself.
        """
        path = ledger if ledger is not None else _budget_ledger(
            tmp_path, rows or [], name="hold-ledger.jsonl")
        applied.clear()
        pytest.raises(ST.LockHeld,
                      lambda: VG._wait_for_tests_slot(max_wait_s, ledger=path))
        assert len(applied) == 1, applied
        return applied[0]

    # (a) No measurement exists: the standing constant still binds, exactly as before.
    assert VG.measured_tests_lock_hold(missing) == 0.0
    assert _ask(ledger=missing) == 300.0, "a ledger with no rows lost the 300 s floor"
    assert _ask(rows=[]) == 300.0

    # (b) A measured hold ABOVE the constant lifts the queue to it. This is the fix: the
    # hold is 3x the queue that has been losing to it.
    assert _ask(rows=[_drawn_row(903.8)]) == 903.8
    assert _ask(rows=[_drawn_row(903.8), _drawn_row(1112.6)]) == 1112.6, (
        "the ceiling is the LONGEST measured hold, not the newest or the mean: the "
        "collision it has to survive is the worst one on the tail")

    # (c) It is the ROW's wall clock, not the inner draw's: `_drawn_row` costs both the
    # same here, and a re-ask's `parallel_retry.seconds` is a fraction of the hold.
    assert _ask(rows=[_drawn_row(903.8, retry_seconds=204.0)]) == 903.8

    # (d) A hold SMALLER than the constant never lowers it — the floor is a floor.
    assert _ask(rows=[_drawn_row(5.0)]) == 300.0

    # (e) The two starved shapes contribute nothing, at any size. Without this filter the
    # derivation feeds on itself: a starved row reports `seconds` ~= the ceiling it just
    # failed, so the next probe would queue longer than the last, forever.
    assert _ask(rows=[_starved_row(1112.6), _starved_row(900.0, ran=True),
                      _drawn_row(60.0)]) == 300.0, (
        "a row that never held the lock raised the queue: its `seconds` is a demand on "
        "the lock, not a measurement of holding it")
    # A row that is not a land, and a row with no `guards` block at all, are not holds.
    assert _ask(rows=[{"event": "gate", "rung": "tests",
                       "guards": {"seconds": 5000.0, "candidate": {"ran": 4000}}},
                      {"event": "vault_land", "ok": True}]) == 300.0

    # (f) The gate's own ceiling is the outer bound, so no single enormous row can turn a
    # synchronous land into an unbounded one: the widest queue this can now state is the
    # wait the gate's `tests` rung already tolerates for the identical lock.
    assert _ask(rows=[_drawn_row(9000.0)]) == Gate.SERIAL_MAX_WAIT

    # (g) An explicit ask still narrows, and still cannot widen — past the derived
    # ceiling, which is what it used to be clamped by.
    assert _ask(rows=[_drawn_row(1112.6)]) == 1112.6
    assert _ask(rows=[_drawn_row(1112.6)], max_wait_s=12.0) == 12.0
    assert _ask(rows=[_drawn_row(1112.6)], max_wait_s=9000.0) == 1112.6, (
        "an explicit ask walked past the derived ceiling")

    # (h) The stated total a probe may take grows by the SAME figure, so `run_budget`'s
    # clamp and the queue cannot disagree about what the land is allowed.
    hold_ledger = _budget_ledger(tmp_path, [_drawn_row(1112.6)], name="hold2.jsonl")
    assert VG.probe_wall_bound(300.0, ledger=hold_ledger) == (
        300.0 + 1112.6 + VG.GROUP_TERM_GRACE_S + VG.REAP_DRAIN_S)
    assert VG.probe_wall_bound(300.0, ledger=missing) == (
        300.0 + VG.PROBE_QUEUE_MAX_WAIT_S + VG.GROUP_TERM_GRACE_S + VG.REAP_DRAIN_S)
    assert VG.probe_queue_ceiling(ledger=hold_ledger) == 1112.6

    # (i) The default input is the real ledger, not a path only this test passes: a row
    # appended where production appends its own is what the next probe will read.
    S.append_event(_drawn_row(777.7), path=S.LEDGER_PATH)
    assert VG.measured_tests_lock_hold() == 777.7, (
        "`measured_tests_lock_hold` is not reading `state.LEDGER_PATH`, so production "
        "derives its queue from a ledger nobody writes")


def test_both_arms_of_the_tests_lock_queue_record_the_seconds_they_waited(
        tmp_path, monkeypatch, vault, guard_tree, probed):
    """#4408 clauses 1, 2 and 3: one land wins the tests lock after a real wait, one
    loses it, and BOTH rows say what the queue cost them.

    Before this, only the winner could say so. `report["lock_wait_s"] = waited` was
    reached on the success path alone, the exception path returned a reason and no wait,
    and `_guards_row` writes the key only when truthy — so the seeded 0.0 was dropped on
    exactly the rows the queue caused. Over `event == "vault_land"` rows from 2026-11-12
    to 2026-11-24 that launched no draw at all, 59 of 59 carry no `guards.lock_wait_s`,
    58 of them naming `the gate's tests lock stayed busy for the whole queue` as their
    own cause: the row blamed the queue and could not price it, and #3718's derived
    budget, which reads measured seconds off these same rows, never saw starvation as an
    input. The 2026-11-24 land that turned main red (#4543, vault `c73d21c9`) is one of
    these rows, so the missing figure was the difference between a detectable outage and
    a silent one.

    The starvation arm is reproduced for real: the gate's tests lock is held by an
    ordinary `state.Lock` (a `flock`, so a dead holder could never do this — no
    pid-liveness check is involved), the module's own floor is patched to 2.0 s so the node
    cannot cost minutes on a box whose probe runs long — the queue that actually binds is
    arm 1's measured hold, which is asserted below rather than assumed — and the assertion
    is made on the LEDGER ROW, across the seam #4408 says is missing the number. The lock
    path is redirected into `tmp_path` so this node cannot collide with the sibling that
    holds the real `state.GATE_TESTS_LOCK_PATH` from a timer thread under `-n 8`.
    """
    import threading

    monkeypatch.setattr(S, "GATE_TESTS_LOCK_PATH", tmp_path / "gate-tests.lock")
    assert S.GATE_TESTS_LOCK_PATH.parent == tmp_path

    # ---- arm 1: the probe WAITS and then WINS. The wait is recorded, and a probe that
    # reached a verdict carries no #3718 marker.
    _prose(vault, SKILL_AT_FOUR, commit=True)
    probed(guard_tree, vault)
    held = S.Lock(S.GATE_TESTS_LOCK_PATH, owner="test-holding-the-gate-tests-rung")
    held.acquire()
    timer = threading.Timer(3.0, held.release)
    timer.daemon = True
    timer.start()
    try:
        _prose(vault, "---\nname: foo\n---\nstores: 4\n\n#4408 won the slot.\n")
        out_win = V.land(["skills/foo/SKILL.md"], "#4408 the slot frees", item_id=None)
    finally:
        timer.cancel()
        held.release()

    assert out_win["ok"] is True, out_win
    won = _events("vault_land")[-1]["guards"]
    assert won["state"] == "checked" and won["refuse"] is False, won
    assert won["candidate"]["ran"] == 1, won
    assert won["lock_wait_s"] >= 1.0, (
        f"the probe that queued behind a 3.0 s hold recorded {won.get('lock_wait_s')}: "
        "the winner's wait is not reaching the row")
    assert "heavy_rung_verdict" not in won, (
        "a probe that launched its draw and reached a verdict wears the no-verdict marker")
    assert won["seconds"] >= won["lock_wait_s"], won

    # ---- arm 2: the probe queues for the whole ceiling and LOSES. The skip is what #2036
    # ruled it must be — `skipped`, no refusal, no candidate, and the land still commits —
    # and the ONLY thing that changes is that it now prices itself.
    #
    # First, for free, the derivation is observed across the land seam: arm 1's own row is
    # now in the ledger tail, and it is a row that HELD the lock, so the queue's ceiling has
    # risen to the hold arm 1 just measured. Read off the module the way `agreement` reads
    # it, with the floor patched down to 2.0 s, the ceiling must be exactly arm 1's seconds.
    monkeypatch.setattr(VG, "PROBE_QUEUE_MAX_WAIT_S", 2.0)
    assert VG.measured_tests_lock_hold() == won["seconds"], (
        "the hold derived from the ledger is not the seconds the winning probe reported: "
        "arm 1 landed a real draw, so its row is the measurement arm 2 queues against")
    assert VG.probe_queue_ceiling() == max(2.0, won["seconds"])
    loser = S.Lock(S.GATE_TESTS_LOCK_PATH, owner="test-holding-the-gate-tests-rung")
    loser.acquire()
    try:
        _prose(vault, "---\nname: foo\n---\nstores: 5\n\n#4408 lost the slot.\n")
        out_lose = V.land(["skills/foo/SKILL.md"], "#4408 the slot stays busy",
                          item_id=None)
    finally:
        loser.release()

    assert out_lose["ok"] is True, (
        f"a starved probe blocked a land: {out_lose}")   # #2036: an outage is never a veto
    lost = _events("vault_land")[-1]["guards"]
    assert lost["state"] == "skipped" and lost["refuse"] is False, lost
    assert "candidate" not in lost and "unadjudicated" not in lost, lost
    assert lost["reason"].startswith(
        "the gate's tests lock stayed busy for the whole queue: "), lost["reason"]
    assert lost["heavy_rung_verdict"].startswith(
        "no heavy-rung verdict: the probe launched no test draw at all"), lost
    # The wait must be the ceiling IT was given, and that ceiling is the derived one: arm
    # 1 landed a real draw a moment ago, so its own reported hold is the measurement arm 2
    # queues against — the patched 2.0 s floor is only a floor, and the first thing this
    # node caught when it was written was arm 2 queueing 6.0 s because arm 1 had held the
    # lock for 6.0 s. `state.Lock.acquire_wait` polls every 2.0 s and raises at the first
    # poll past its deadline, so the recorded wait is the ceiling rounded up by < 2 s.
    expected = max(2.0, won["seconds"])
    assert expected - 0.2 <= lost["lock_wait_s"] <= expected + 2.5, (
        f"a probe that queued the whole {expected} s ceiling recorded "
        f"{lost.get('lock_wait_s')!r} on its row: either the seeded 0.0 is being dropped "
        "again (the #4408 defect), or the figure on the row is not the queue's")
    assert lost["seconds"] >= lost["lock_wait_s"], (
        "`seconds` is the whole probe and `lock_wait_s` the part the queue took — "
        f"{lost['seconds']} vs {lost['lock_wait_s']}")
    # The two arms differ in exactly one respect besides the verdict they reached.
    assert won["lock_wait_s"] > 0.0 and lost["lock_wait_s"] > 0.0
    assert ("heavy_rung_verdict" in lost) and ("heavy_rung_verdict" not in won)


def test_the_guards_row_docstring_promises_only_what_the_writer_now_writes():
    """#4408 clause 5: `_guards_row`'s own prose about `lock_wait_s`.

    The docstring told a reader that for a `skipped` row "`seconds` is the whole probe and
    `lock_wait_s` how much of it was queueing behind the gate's `tests` rung". On the rows
    whose cause WAS that queue it was false — the key was absent on all 59 of them — which
    is the worst kind of stale promise, because the reader who trusts it is the reader
    auditing starvation. The paragraph now states what the writer emits for a LockHeld
    skip and what the key's ABSENCE means once a starved row carries it, and this node
    pins the two halves against each other: the sentences the prose makes about a 300.0 s
    wait and about 0.0 are executed against the writer in the same breath, so the claim
    cannot move away from the behaviour without this node going red.
    """
    doc = V._guards_row.__doc__
    assert "`seconds` is the whole probe and `lock_wait_s` how much of it" in doc
    # The two claims the fix makes true, quoted as the docstring states them.
    assert "a LockHeld skip carries `lock_wait_s` non-zero" in doc, (
        "the docstring does not promise the number the starved row now carries")
    assert ("means no wait was MEASURED" in doc
            and 'never "the queue was free"' in doc), (
        "the docstring still lets an absent key be read as an idle queue")
    assert "#4408" in doc, "the paragraph does not say which round made it true"

    # ...and each claim is what the writer does, executed rather than asserted about.
    starved = V._guards_row({"state": "skipped", "refuse": False, "seconds": 302.4,
                             "budget": 900.0, "lock_wait_s": 300.0,
                             "reason": "the gate's tests lock stayed busy for the "
                                       "whole queue: canned"})
    assert starved["lock_wait_s"] == 300.0, starved
    assert starved["state"] == "skipped" and starved["refuse"] is False, starved
    assert "candidate" not in starved, starved
    never_measured = V._guards_row({"state": "skipped", "refuse": False,
                                    "seconds": 0.3, "lock_wait_s": 0.0})
    assert "lock_wait_s" not in never_measured, (
        "a 0.0 wait is being written, so the key's absence no longer means the narrow "
        "thing the docstring now says it means")


# ──── #4692: an ENGINE-completed `status` drift cannot bar the round that adds a field ────
#
# The lane above refuses every dispatch-affecting HEAD -> tree move, and one of those moves
# is a lie: `app/autonomy.py` stamps `status: in_progress` when a job starts and re-arms it to
# `up_next` when the job COMPLETES, so a task that commits the vault DURING its own run leaves
# HEAD holding a mid-run snapshot and nothing can be landed on that note until the NEXT run's
# whole-tree pre-flight commit clears it — unreviewed. Measured on 2026-11-28 on the live
# board: `autonomy/79-retention-sweep.md` at HEAD `status: in_progress` with
# `last_run`/`last_attempt` `2026-11-28T06:01:38.416605+00:00` against a working tree holding
# `status: up_next` with all three stamps at `2026-11-29T06:02:46.452634+00:00`, and
# `python -m scripts.automod.vault_round validate autonomy/79-retention-sweep.md` exiting 1
# naming exactly that pair. The two stamps below are those measured values. What decides the
# pair is not the pair — `in_progress -> up_next` reads the same whether the scheduler or a
# round wrote it — but whether the engine's own stamps advanced with it, which is why the
# refusal has to survive the identical status move with the stamps unmoved.

#: HEAD's stamp and the completion's stamp, verbatim from the live note above.
DRIFT_T0 = "2026-11-28T06:01:38.416605+00:00"
DRIFT_T1 = "2026-11-29T06:02:46.452634+00:00"

#: The one field #4689 came to add — the artifact declaration the shared maintenance note
#: cannot serve. Not a dispatch field, and the reason this whole guard matters.
ARTIFACT_FM = ("output_artifact: /home/alansrobotlab/lloyd-data/_pipeline/reflection/"
               "data-pipeline-{date}.md\n")


def _stamped_task_text(status, stamp, *, frequency="daily", extra_fm=""):
    """A task note in the shape the engine leaves behind: dispatch fields plus its stamps."""
    return ("---\nid: 1\nstatus: " + status + "\nfrequency: " + frequency + "\n"
            + f"last_run: '{stamp}'\nlast_attempt: '{stamp}'\nupdated: '{stamp}'\n"
            + extra_fm + "---\n\n" + CONTRACT + "\n\n# task\n")


def _engine_completed_task_vault(tmp_path, monkeypatch, *, stamps_moved=True, extra_fm="",
                                tree_frequency="daily"):
    """A scratch vault whose HEAD is a MID-RUN snapshot of its own task note.

    HEAD holds `status: in_progress` with every stamp at T0 — the bytes as of a commit made
    while the job was in flight — and the working tree holds the engine's re-arm. With
    `stamps_moved=False` the tree carries the same status move and the SAME stamps, which is
    the shape that must stay refused: one key differs between the two writes, and only the
    stamps say who wrote them.

    `LLOYD_DATA` is aimed at this node's tree, and `GRADER` is taken away, for the two
    reasons #3464's nodes give: a predicate that resolves the runs root per call must see a
    directory this node owns, and a `land()` must not inherit the real review grader that
    `agent_mcp/automod.py` wires onto the module attribute.
    """
    r = _scratch_vault(tmp_path, monkeypatch, mock_loaders=True)
    (r / TASK_REL).write_text(_stamped_task_text("in_progress", DRIFT_T0), encoding="utf-8")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "the run commits the vault mid-flight: HEAD is in_progress")
    (r / TASK_REL).write_text(
        _stamped_task_text("up_next", DRIFT_T1 if stamps_moved else DRIFT_T0,
                           frequency=tree_frequency, extra_fm=extra_fm), encoding="utf-8")
    monkeypatch.setenv("LLOYD_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(V, "GRADER", None)
    return r


def test_a_completed_run_does_not_bar_the_round_that_adds_a_field(tmp_path, monkeypatch):
    """Clause 3: the note the engine just re-armed is exactly the note a round may edit.

    Both files in the batch matter: the drifted task carrying the new `output_artifact:` line,
    and a second path the same land carries — because before this predicate the drift refused
    the task and `_land`'s errors branch reverts EVERY path, so the second one never landed
    either and the review never ran.
    """
    r = _engine_completed_task_vault(tmp_path, monkeypatch, extra_fm=ARTIFACT_FM)
    note = _stage_text(r, "knowledge/drift-note.md",
                       "---\ntype: research\n---\n# drift\n")
    # Path-scoped, NOT `_rc_commit`: that helper runs `git add -A`, which would commit the
    # task note's drift into HEAD too and leave this node with nothing to refuse.
    git(r, "add", note)
    git(r, "commit", "-q", "-m", "add the note the same round has to land")
    (r / note).write_text("---\ntype: research\n---\n# drift\n\nExtended.\n",
                           encoding="utf-8")

    errors, buckets = V.validate([TASK_REL, note])
    assert errors == [], errors
    assert TASK_REL in buckets["validated"], buckets
    assert not buckets["denied"], buckets

    V.land([TASK_REL, note], "#4692: declare the artifact on the note that just completed")
    head = git(r, "show", f"HEAD:{TASK_REL}").stdout
    assert "status: up_next" in head, head
    assert ARTIFACT_FM.strip() in head, "the field the round came to add did not land"
    for stamp in (DRIFT_T1,):
        assert head.count(stamp) == 3, (
            "HEAD must carry the COMPLETION's stamps (all three at T1), not the mid-run "
            f"snapshot's T0: {head}")
    assert DRIFT_T0 not in head, "the mid-run stamp survived into the committed note"
    assert _events("vault_land")[-1]["ok"] is True


def test_the_lane_asks_the_engine_completion_predicate_and_holds_no_copy_of_it(
        tmp_path, monkeypatch):
    """Clause 3 (the drift rail): the lane adds only the CALL, never the conditions.

    The spy proves the call and its arguments — the lane's own path plus the two maps it
    parsed out of `git show HEAD:`, YAML-typed, which is the whole reason the exemption can
    be decided in `policy` at all. The AST half is what keeps it true six months from now:
    a lane that hardcodes `in_progress` or reads a stamp field has started deciding by
    itself, and that is how a three-lane rule quietly becomes three rules. The names below
    are the predicate's vocabulary (`ENGINE_COMPLETION_STAMPS`' fields, its running status,
    its own helper) on top of #3464's park/run-record bans.
    """
    import ast as _ast
    import inspect

    from app.harness import policy as P

    _engine_completed_task_vault(tmp_path, monkeypatch, extra_fm=ARTIFACT_FM)
    seen: list[tuple] = []
    real = P.engine_completion_allowed

    def spy(path, old_fm, new_fm):
        seen.append((path, old_fm, new_fm))
        return real(path, old_fm, new_fm)

    monkeypatch.setattr(P, "engine_completion_allowed", spy)
    errors, _ = V.validate([TASK_REL])
    assert errors == [], errors
    assert seen, "the lane exempted the drift without asking the shared predicate"
    assert seen[0][0] == TASK_REL, seen[0]
    assert seen[0][1] == {"id": 1, "status": "in_progress", "frequency": "daily",
                          "last_run": DRIFT_T0, "last_attempt": DRIFT_T0,
                          "updated": DRIFT_T0}, seen[0]
    assert seen[0][2].get("status") == "up_next", seen[0]
    assert seen[0][2].get("updated") == DRIFT_T1, seen[0]
    assert seen[0][2].get("output_artifact"), "the added field never reached the predicate"

    fn = _ast.parse(inspect.getsource(V.schedule_state_errors)).body[0]
    body = fn.body[1:] if (fn.body and isinstance(fn.body[0], _ast.Expr)
                           and isinstance(fn.body[0].value, _ast.Constant)
                           and isinstance(fn.body[0].value.value, str)) else fn.body
    names = set()
    for node in body:
        for sub in _ast.walk(node):
            if isinstance(sub, _ast.Name):
                names.add(sub.id)
            elif isinstance(sub, _ast.Attribute):
                names.add(sub.attr)
            elif isinstance(sub, _ast.Constant) and isinstance(sub.value, str):
                names.add(sub.value)
    joined = " ".join(sorted(names)).lower()
    for stolen in ("in_progress", "last_run", "last_attempt", "updated",
                   "engine_completion_stamps", "running_status",
                   "completion_stamp_advanced", "same_schedule_value"):
        assert stolen not in joined, (
            f"`schedule_state_errors` names `{stolen}` in its code, so this lane has begun "
            "deciding an engine completion itself instead of asking policy")
    called = {n.id for n in _ast.walk(fn) if isinstance(n, _ast.Name)}
    assert {"first_arm_allowed", "engine_completion_allowed"} <= called, (
        f"the lane must ask both shared predicates; it calls {sorted(called)}")


def test_the_same_status_move_with_the_stamps_unchanged_still_refuses_the_batch(
        tmp_path, monkeypatch):
    """Clause 4: without an advanced stamp this is a round editing a status line, and it fails.

    The bytes are the same shape as the accepted case — `status: in_progress -> up_next` plus
    the new field — and the ONLY difference is that the three stamps sit at HEAD's values. The
    refusal must be the same words the rail has always used, and the whole batch must go back:
    the note this land also carried is reverted with the task, not landed beside a refusal.
    """
    r = _engine_completed_task_vault(tmp_path, monkeypatch, stamps_moved=False,
                                     extra_fm=ARTIFACT_FM)
    note = _stage_text(r, "knowledge/drift-note.md",
                       "---\ntype: research\n---\n# drift\n")
    # Path-scoped, NOT `_rc_commit`: that helper runs `git add -A`, which would commit the
    # task note's drift into HEAD too and leave this node with nothing to refuse.
    git(r, "add", note)
    git(r, "commit", "-q", "-m", "add the note the same round has to land")
    (r / note).write_text("---\ntype: research\n---\n# drift\n\nExtended.\n",
                          encoding="utf-8")

    errors, _buckets = V.validate([TASK_REL, note])
    assert any("status" in e and "in_progress -> up_next" in e
               and "dispatch-affecting" in e for e in errors), errors
    assert any("land the rest" in e for e in errors), (
        "the refusal no longer tells the round to land the rest and let a granted call move "
        "status, which is the sentence a human reads")

    with pytest.raises(V.VaultRoundError, match="reverted"):
        V.land([TASK_REL, note], "arm a task by hand and call it a completion")
    assert (r / TASK_REL).read_text(encoding="utf-8") == _stamped_task_text(
        "in_progress", DRIFT_T0), "the drifted task survived a refused land"
    assert (r / note).read_text(encoding="utf-8") == (
        "---\ntype: research\n---\n# drift\n"), (
        "the batch's second path kept the round's edit while the task note was refused: "
        "`_land`'s errors branch reverts EVERY path, which is what stops one drifting note "
        "from being paid for with unrelated work")
    assert git(r, "status", "--porcelain").stdout.strip() == "", (
        f"the tree is not back at HEAD: {git(r, 'status', '--porcelain').stdout}")
    assert TASK_REL in _events("vault_land")[-1]["reverted"]


def test_a_re_timed_task_is_refused_even_in_the_run_that_just_completed_it(
        tmp_path, monkeypatch):
    """The exemption is a completion, not a blanket: a cadence move riding along is refused.

    `frequency: daily -> weekly` beside a genuine re-arm is the shape a round could use to
    re-time a series while the engine's own stamps make the write look like bookkeeping. The
    predicate refuses the whole write (policy's own tests cover the field-by-field half); this
    node pins that the refusal reaches THIS lane's wording, with the stamps advanced.
    """
    _engine_completed_task_vault(tmp_path, monkeypatch, tree_frequency="weekly")
    errors, _ = V.validate([TASK_REL])
    assert any("frequency" in e and "dispatch-affecting" in e for e in errors), errors
    assert any("status" in e for e in errors), errors


# ======================================================================================
# #4806 — the `LINE_CITE` ban at THIS door.
#
# #4718 built the ban and its matcher in `scripts/skill_lint.py::check_line_cites`, and wired
# it into neither of Lloyd's two commit doors: at the base of this round
# `git grep -n "check_line_cites" -- scripts/automod/` returned nothing (rc=1), and
# `git log --oneline -S'check_line_cites'` carried exactly one commit, the ban itself. The one
# reader of the rule was `tests/test_skill_lint_gates.py`, which scans the LIVE vault, so an
# offence was reported hours after the write that made it rather than refused by it — which is
# what happened on 2026-12-03: vault `7e0498a2e` (a nightly Knowledge Write) put
# `app/sessions_io.py:297-298` into
# `skills/nightly-reflection-knowledge-analysis/SKILL.md`, `automod_vault_land` validated it
# and committed it, and `main` went red at the next round's `tests` rung on a diff nobody was
# writing. These nodes are the door, not the report: they call `validate` on proposed bytes and
# ask whether the landing is refused.
#
# Deliberately NOT asserted here, because both are rulings #4806 leaves open rather than
# behaviour this round built: that a stale `LINE_CITE_EXEMPT` entry should fail anything (it is
# reported today — clause 3's node pins that a vanished keep still does NOT refuse), and that
# the ban should reach a skill's sibling `.md` (clause 4's node pins that it does not reach
# them today, so a green scan here is "the served SKILL.md files are clean", never "the corpus
# is clean").
# ======================================================================================

#: The offending text as the incident spelled it. The matcher
# (`scripts/skill_lint.py::LINE_CITE_RE`) stops at the digits, so the cite it keys and prints
# is `app/sessions_io.py:297` and the `-298` is the range's tail, not part of the finding.
LC_CITED_BODY = """---
name: {slug}
---
# {title}

The list is built in `app/sessions_io.py:297-298`, which is where the slug is made.
"""

#: Same shape, no digits anywhere: the healthy twin every node below needs, so a refusal that
#: would fire on ANY body cannot pass as "the door works".
LC_CLEAN_BODY = """---
name: {slug}
---
# {title}

The list is built in `app/sessions_io.py::background_slug`, which is where the slug is made.
"""


def _cite_errors(errors):
    """Just this door's line-cite refusals out of everything `validate` returned.

    Filtering rather than asserting the whole list is what keeps these nodes about one rule:
    a scratch vault can be refused by a neighbouring rail for a reason this item is not about,
    and that must not read as the cite door working.
    """
    return [e for e in errors if "skill line cite" in e]


def test_validate_refuses_a_skill_body_carrying_a_bare_line_cite(vault):
    """#4806 clause 1: the proposed bytes are refused, and the refusal names both ends.

    Before this round the same call returned `[]` — the measured red-before of the acceptance
    check — because nothing between the write and the commit had ever read the ban. The
    fixture's slug is asserted out of `LINE_CITE_EXEMPT` first: an exempt slug would make this
    node pass on a refusal that was never asked for.
    """
    import scripts.skill_lint as sl

    rel = "skills/foo/SKILL.md"
    assert "foo" not in sl.LINE_CITE_EXEMPT, \
        "an exempt fixture slug would make this node vacuous"
    assert V.skill_line_cite_errors([rel]) == [], "the seeded body carries no cite"
    _stage_text(vault, rel, LC_CITED_BODY.format(slug="foo", title="foo"))

    errors, _buckets = V.validate([rel])
    assert errors, "a bare line cite in a served SKILL.md must not be landable"
    cites = _cite_errors(errors)
    assert len(cites) == 1, cites
    assert "app/sessions_io.py:297" in cites[0], \
        "the refusal must name the cite it objects to"
    assert rel in cites[0], "…and the file the author has to edit"
    assert "#4718" in cites[0] and "LINE_CITE_EXEMPT" in cites[0], \
        "the refusal must say which rule it is and the two ways out"


def test_validate_lands_a_skill_whose_cite_skill_lint_carries(vault):
    """#4806 clause 2: the exemption semantics are skill_lint's, not a matcher written here.

    The same bytes are landed under the slug `LINE_CITE_EXEMPT` carries and refused under a slug
    it does not, in one node — the pair is the proof this door delegates. A per-skill blanket
    (or a copy of the matcher that forgot the map) fails one half or the other, and the map here
    is the live one: `protected_paths.py:157` is the entry an author cannot remove, because the
    bullet holding it cites the number as a dated witness.
    """
    import scripts.skill_lint as sl

    carried = "skills/nightly-reflection-config/SKILL.md"
    assert "protected_paths.py:157" in sl.LINE_CITE_EXEMPT["nightly-reflection-config"], \
        "the exemption this node leans on is gone from the map"
    body = ("---\nname: nightly-reflection-config\n---\n"
            "# nightly-reflection-config\n\n"
            "Front matter reached every skill at HEAD `cd201f9a` (protected_paths.py:157),\n"
            "which is the evidence, not an anchor.\n")
    assert sl.check_line_cites("nightly-reflection-config", body) == [], \
        "skill_lint itself must find nothing, or the clause is about a different map"
    _stage_text(vault, carried, body)
    assert _cite_errors(V.validate([carried])[0]) == [], \
        "a carried cite must land exactly as it does today"

    # The same text under an uncarried slug is an offence: keyed per cite, per skill.
    same_bytes = "skills/foo/SKILL.md"
    _stage_text(vault, same_bytes, body.replace("nightly-reflection-config", "foo"))
    cites = _cite_errors(V.validate([same_bytes])[0])
    assert len(cites) == 1 and "protected_paths.py:157" in cites[0], cites


def test_validate_does_not_refuse_a_carried_cite_whose_line_has_vanished(vault, monkeypatch):
    """#4806 clause 3: staleness stays reported, so the door cannot refuse what it cannot fix.

    `skill_lint.unlisted_line_cite_findings` adds exemptions whose cite has gone back into the
    finding list, and until #4858 `nightly-reflection-signals` sat in that state on the live
    corpus — so a door built on that filter would have refused the next nightly land of a file
    the round never touched. The predicate here is `check_line_cites`, which only ever asks what
    the body actually cites. The stale keep is still reported by its own helper, asserted below:
    this node says the two questions stay separate, not that staleness is fine.

    The state is SYNTHETIC since #4858, and that is the fix rather than a weakening: the item
    removed the only vanished keeps the corpus had, so a node that read a live one would be
    asserting a defect back into existence. The map is asserted clean first — zero vanished
    keeps shipped — and then one keep is planted to model the shape the door must not refuse.
    """
    import scripts.skill_lint as sl

    assert not sl.LINE_CITE_EXEMPT.get("nightly-reflection-signals"), (
        "the keep #4858 deleted is back, so the corpus is stale again and the state planted "
        "below is no longer synthetic — read the live one, which is what this node did before")
    monkeypatch.setitem(sl.LINE_CITE_EXEMPT, "foo", {"gone.py:5": "a keep whose line moved"})

    rel = "skills/foo/SKILL.md"
    _stage_text(vault, rel, LC_CLEAN_BODY.format(slug="foo", title="foo"))
    assert [e["cite"] for e in sl.check_stale_line_cite_exemptions("foo",
                                                                   (vault / rel).read_text())] \
        == ["gone.py:5"], "the stale keep must still be REPORTED"

    assert V.skill_line_cite_errors([rel]) == [], \
        "a vanished exemption is not a cite the body carries"
    assert _cite_errors(V.validate([rel])[0]) == [], \
        "refusing a corpus state the landing cannot edit is the wedge this clause forbids"


def test_the_cite_door_scopes_to_a_skill_body_and_nowhere_else(vault):
    """#4806 clause 4: the selector is `skills/<slug>/SKILL.md`, and the same cite elsewhere is untouched.

    Three neighbours carry the identical text: a skill's sibling `.md`, a `knowledge/` note, and
    a deeper path that merely ends in `SKILL.md`. None is refused, and the fixture is proved
    non-vacuous by the fourth write — the same body as a served `SKILL.md`, which IS refused.
    That asymmetry is the known scope limit, not an oversight: `check_line_cites` is handed one
    file's content, so widening to siblings is #4806's open ruling and a clean scan of this door
    may be reported only as the served SKILL.md files being clean.
    """
    cited = LC_CITED_BODY
    sibling = _stage_text(vault, "skills/foo/step-1-detail.md",
                          cited.format(slug="foo", title="step 1"))
    note = _stage_text(vault, "knowledge/cited.md",
                       "---\ntype: reference\n---\n# cited\n\n"
                       "See `app/sessions_io.py:297-298` for the slug.\n")
    deep = _stage_text(vault, "skills/foo/nested/SKILL.md",
                       cited.format(slug="nested", title="nested"))

    for rel in (sibling, note, deep):
        assert V.skill_line_cite_errors([rel]) == [], f"{rel} is outside the ban's scope"
        assert _cite_errors(V.validate([rel])[0]) == [], f"{rel} must not be refused by it"

    served = _stage_text(vault, "skills/zaz/SKILL.md", cited.format(slug="zaz", title="zaz"))
    assert len(_cite_errors(V.validate([served])[0])) == 1, \
        "a fixture nothing would have refused makes the three assertions above worthless"


def test_the_one_argument_validate_callers_still_reach_the_cite_door(vault, capsys):
    """#4806 clause 5's in-repo half: `validate(paths)` with no session_id, CLI included.

    `tests/test_okf_type_taxonomy.py` and the `validate` subcommand at the bottom of
    `vault_round.py` both call it with one positional argument, so the door has to sit behind
    that signature too and the CLI has to report the refusal rather than wave it through. The
    rest of clause 5 is the three-file run itself, cited in the round report.
    """
    rel = "skills/foo/SKILL.md"
    _stage_text(vault, rel, LC_CITED_BODY.format(slug="foo", title="foo"))

    errors, _buckets = V.validate([rel])          # one argument, exactly as those callers do
    assert len(_cite_errors(errors)) == 1, errors

    rc = V.main(["validate", rel])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["ok"] is False, out
    assert any("app/sessions_io.py:297" in e for e in out["errors"]), out

    _stage_text(vault, rel, LC_CLEAN_BODY.format(slug="foo", title="foo"))
    assert V.main(["validate", rel]) == 0, capsys.readouterr().out


def test_the_validate_subprocess_refuses_the_cite_as_a_real_process(vault):
    """#4806 clause 5's other caller, across its actual process boundary.

    `python -m scripts.automod.vault_round validate <path>` is a separate interpreter: it
    re-imports this module in the child, so the child's own module-level `VAULT` would be the
    live vault unless the documented override names the scratch one — which is what
    `LLOYD_VAULT_ROOT` is for, and why the child is pointed rather than patched. A refusal
    that only existed inside this process would be a refusal the CLI keeps printing `ok: true`
    for, so both halves are measured on the exit code and the JSON, not on an in-process call.
    """
    rel = _stage_text(vault, "skills/foo/SKILL.md",
                      LC_CITED_BODY.format(slug="foo", title="foo"))
    env = {**os.environ, "LLOYD_VAULT_ROOT": str(vault), "PYTHONPATH": str(repo())}

    def run():
        return subprocess.run(
            [sys.executable, "-m", "scripts.automod.vault_round", "validate", rel],
            cwd=str(repo()), env=env, capture_output=True, text=True)

    bad = run()
    assert bad.returncode == 1, (bad.returncode, bad.stdout, bad.stderr)
    payload = json.loads(bad.stdout)
    assert payload["ok"] is False, payload
    assert any("app/sessions_io.py:297" in e and rel in e for e in payload["errors"]), payload

    _stage_text(vault, rel, LC_CLEAN_BODY.format(slug="foo", title="foo"))
    good = run()
    assert good.returncode == 0, (good.returncode, good.stdout, good.stderr)
    assert json.loads(good.stdout)["ok"] is True, good.stdout


def test_a_knowledge_write_landing_a_bare_line_cite_never_reaches_the_commit(
        livevalidatorvault):
    """#4806 clause 1 at the route the incident actually took, through the real loader.

    Vault `7e0498a2e` was not a `validate` call, it was a land: the nightly wrote the cite into
    an existing served `SKILL.md` and asked the loop to commit it. So this node writes those
    bytes into the scratch vault's own skill and calls `V.land`, through
    `livevalidatorvault` — the fixture that leaves the loader subprocess unmocked, because the
    incident crossed that boundary and a mocked one could not have missed the ban. Asserted:
    the raise names the cite and the path; the commit did not happen; the ledger row for the
    refusal carries the cite as its error, so the ledger can answer "which skill, on what"; and
    the working tree is back at HEAD's text, which is what makes a refusal recoverable rather
    than an edit the loop made on the writer's behalf.
    """
    rel = "skills/foo/SKILL.md"
    seeded = (livevalidatorvault / rel).read_text(encoding="utf-8")
    (livevalidatorvault / rel).write_text(
        LC_CITED_BODY.format(slug="foo", title="foo"), encoding="utf-8")

    with pytest.raises(V.VaultRoundError) as e:
        V.land([rel], "nightly: knowledge write 2026-12-03")
    msg = str(e.value)
    assert "app/sessions_io.py:297" in msg and rel in msg, msg

    assert git(livevalidatorvault, "show", f"HEAD:{rel}").stdout == seeded, \
        "the cite must not be in the commit the refused land did not make"
    assert (livevalidatorvault / rel).read_text(encoding="utf-8") == seeded, \
        "the revert leaves HEAD's text, not an edited body"
    ev = _events("vault_land")[-1]
    assert ev["ok"] is False and ev["paths"] == [rel], ev
    assert any("skill line cite" in x for x in ev["errors"]), ev


def test_a_slug_whose_three_keeps_vanished_lands_with_all_three_through_the_door(vault,
                                                                                monkeypatch):
    """#4806 clause 3's subject at the door, with the corpus's three REAL vanished keeps planted.

    `nightly-reflection-signals` was the skill the corpus was stale on: measured 2026-12-03,
    three vanished keeps, reported and never failed. This node used to read that state out of
    the shipped map (`test_the_live_stale_slug_lands_with_every_vanished_keep_through_the_door`)
    and so pinned a defect as its own fixture. #4858 deleted those three keeps — their cites had
    moved into the skill's sibling `probes-archive.md`, and #4718's ruling is that a cite leaving
    a served `SKILL.md` takes its exemption entry with it — so the live state is gone, and the
    node rebuilds it here from the same three (path, line) pairs instead of dropping it: same
    cites, same slug, same real `validate`. A body carrying none of them is the exact stale
    shape, so all three are stale by construction. The reporter must say so and the door must
    stay silent. Were this rail built on `unlisted_line_cite_exemptions()` rather than
    `check_line_cites`, the reporter assertion would still pass and the door assertion would
    refuse the land — which is the wedge #4718 ruled against.

    The first assertion is #4858's own outcome: the shipped map must hold nothing for this slug.
    The cites are assembled by `skill_lint._carried`, the module's own joiner, so no banned
    `path.py`-colon-digits literal enters this file.
    """
    import scripts.skill_lint as sl

    slug = "nightly-reflection-signals"
    vanished = [("scripts/automod/review.py", 1717),
                ("app/routers/automod.py", 68),
                ("workers/pool.py", 796)]
    assert not sl.LINE_CITE_EXEMPT.get(slug), \
        ("the three keeps #4858 deleted are back in the shipped map, so the corpus is stale "
         "again and this node is reading live state rather than modelling it")

    carries = {sl._carried(p, ln): sl.GRANDFATHERED_CITE for p, ln in vanished}
    monkeypatch.setitem(sl.LINE_CITE_EXEMPT, slug, carries)
    rel = f"skills/{slug}/SKILL.md"
    body = _stage_text(vault, rel, LC_CLEAN_BODY.format(slug=slug, title=slug))
    text = (vault / rel).read_text(encoding="utf-8")

    stale = sl.check_stale_line_cite_exemptions(slug, text)
    assert len(stale) == len(carries) == 3, \
        (f"every planted cite is stale for this body, so the reporter saw {len(stale)} of "
         f"{len(carries)}: {stale}")
    assert sl.check_line_cites(slug, text) == [], \
        "the matcher itself must find nothing for the body the door is handed"
    assert V.skill_line_cite_errors([body]) == [], \
        "staleness is reported, not refused — the wedge this clause forbids"
    assert _cite_errors(V.validate([body])[0]) == [], \
        f"a stale keep must never block a land: {_cite_errors(V.validate([body])[0])}"


def test_the_cite_door_states_its_two_rulings_as_settled_not_as_owed_to_a_closed_item():
    """#4858 clause 5: the door's own docstring is the only place its scope is written down.

    `skill_line_cite_errors` refused nothing for sibling `*.md` and refused nothing for a
    vanished keep, and both were correct — but the prose beneath them said each was a decision
    still owed on #4806. #4806 shipped on 2026-12-04 as commit ffe370a9 and closed, and #4718's
    owed ledger answered both of its bullets that same evening against widening: sibling cites
    are dated witnesses and staleness stays reported, at this door and in the suite. So the
    behaviour was right and the documentation was a standing false claim about the project's
    state — the shape that makes a later round re-open a question a human has already closed, or
    quietly widen a ban that was ruled against.

    Pinned as text, because behaviour alone cannot tell a reader which of the two readings is
    current: the deferral phrases are gone and the present-tense rulings are still there. The
    phrases to be absent are BUILT by concatenation rather than written out — this is the same
    self-reference trap #4858 hit in `test_skill_lint_gates.py`, where a node asserting a stale
    figure had to restate it to ban it.
    """
    import inspect

    doc = inspect.getsource(V.skill_line_cite_errors)
    for gone in ("owed on " + "#4806", "leaves " + "open", "ruling owed"):
        assert gone not in doc, \
            f"the cite door still defers something ({gone!r}) to an item that closed"
    for standing in ("NOT refused here", "never failed", "never \"the corpus is clean\""):
        assert standing in doc, \
            (f"the cite door no longer states the standing ruling {standing!r} — a reader "
             "cannot tell a settled scope from a gap without it")
    # The ruling's substance, not just its wording: widening to siblings and failing on
    # staleness were both RULED against, so the door may not claim either is undecided.
    assert "#4718" in doc and "2026-12-04" in doc, \
        "the door must name the ruling that settled its scope, not just drop the old one"


# --- #4875: the non-`.py` line cite count must never refuse a land -------------------

#: A served `SKILL.md` whose ONLY line cite names a YAML file, in the shape the real
#: corpus holds 16 times over (`skills/morning-brief-and-triage` cites
#: `references/prefs.yaml:2`, and 43 such cites sit in 16 served skills on 2026-12-04).
LC_NONPY_BODY = """---
name: {slug}
---
# {title}

Read `references/prefs.yaml:12` first, then the symbol at `app/sessions_io.py::background_slug`.
"""


def test_the_cite_door_lands_a_served_skill_holding_a_non_py_line_cite(vault):
    """#4875 clause 4: counting non-`.py` cites must not buy a refusal at either door.

    The count is `scripts/skill_lint.py`'s and the ban is `scripts/skill_lint.py`'s, but the
    door is here, and it calls `skill_lint.check_line_cites` DIRECTLY
    (`scripts/automod/vault_round.py::skill_line_cite_errors`) rather than the report's flat
    filter. So the safe shape is one symbol per question: if the new matcher had widened
    `LINE_CITE_RE` instead of arriving beside it, the four assertions below would be refusals
    and every nightly land touching one of the 16 carrying skills would be refused — the
    bulk-refusal state #4776's ruling refused on the graded axis and #4858's one axis over.

    The middle assertions are what stop this node passing on a door that simply cannot see
    YAML: the shipped non-`.py` matcher is asserted to find the cite, so the green door below
    is a refusal that was declined, not a check that never ran.
    """
    import scripts.skill_lint as sl

    rel = "skills/foo/SKILL.md"
    assert "foo" not in sl.LINE_CITE_EXEMPT, \
        "an exempt fixture slug would make this node vacuous"
    body = LC_NONPY_BODY.format(slug="foo", title="foo")

    assert sl._non_py_line_cites(body) == ["references/prefs.yaml:12"], \
        "the count does not see this cite, so a green door here would prove nothing"
    assert sl.check_line_cites("foo", body) == [], \
        "the graded matcher learned a new extension, which is the widening this clause forbids"
    assert not sl.LINE_CITE_RE.search("see `prefs.yaml:12`"), \
        "`LINE_CITE_RE` matches a non-`.py` extension; both doors widen with it"
    assert sl.LINE_CITE_RE.search("see `app/sessions_io.py:297`"), \
        "the graded `.py` ban stopped matching at all — the other way to fail this clause"

    _stage_text(vault, rel, body)
    assert V.skill_line_cite_errors([rel]) == [], \
        "the door refuses a non-`.py` cite, which is #4776's refused bulk refusal arriving"
    assert _cite_errors(V.validate([rel])[0]) == [], \
        "the shared validate path refuses it even though the dedicated door did not"

    # And the pair that makes both greens mean something: the same fixture shape with `.py`
    # instead of `.yaml` is still refused, so nothing above passed because the door is dead.
    py_rel = "skills/bar/SKILL.md"
    _stage_text(vault, py_rel, body.replace("prefs.yaml:12", "prefs.py:12"))
    assert len(_cite_errors(V.validate([py_rel])[0])) == 1, \
        "the door stopped refusing `.py` cites, so the assertions above measured a dead gate"


# ── The census advisory on the landing door (#4962) ──────────────────────────
#
# `architecture/autonomy-jobs.md` hand-types two figures — how many distinct `skill_name:`
# values and how many id-prefixed task files the board holds — and the node that re-derives
# them carries `@live_vault`, which the gate's `TESTS_MARK_EXPR` deselects. Two of the three
# times the sentence went stale (#4727, #4737, #4917) the task file arrived through THIS
# function, which never reaches `report_at_filing`; the #117 land then reddened four tests at
# its base and needed a hot fix. The linter already prints the same finding (see
# `DOC_SKILL_CENSUS` in `tests/test_validate_tasks_linter.py`); these nodes pin that the
# finding is also emitted by the route that actually puts a file on the board.
#
# Report-only by ruling. A door that refused a task file to protect a paragraph in THIS repo
# would withhold a job in order to fix a sentence it cannot edit in the same commit — the
# doc is not in the vault, so the lander has no route to the figures at all. Clause 4 is
# therefore mostly assertions that nothing happened: the commit stands, no path is refused,
# nothing is reverted, and the refusal chain in `validate()` never sees the census.

CENSUS_TASK_TEXT = "---\nid: 2\nstatus: draft\nskill_name: foo\n---\n\n%s\n\n# new job\n" % CONTRACT


def _census_doc(tmp_path, monkeypatch, *, declared: int, files: int) -> Path:
    """Point `jobs_membership.JOBS_DOC` at a doc claiming these two figures.

    Pointed rather than read for real because the real doc is in this checkout and the board
    under test is a scratch vault, so the live pair would be a fixed pair of numbers that a
    doc edit here would silently invalidate; the figures below are derived from what the
    fixture's board holds after the land, so each node states its own arithmetic.
    """
    from scripts.autonomy import jobs_membership as jm
    doc = tmp_path / "autonomy-jobs.md"
    doc.write_text(f"## The board\n\n`skill_name` returns {declared} values\n"
                   f"across the {files} id-prefixed task files (measured 2026-12-07).\n",
                   encoding="utf-8")
    monkeypatch.setattr(jm, "JOBS_DOC", doc)
    return doc


def test_a_land_creating_a_task_file_carries_the_census_advisory_and_still_lands(
        vault, tmp_path, monkeypatch):
    """Clause 4: the drift is in the outcome AND the ledger row, and the commit is unchanged.

    The vault fixture's board holds `1-task.md`, which declares nothing, so after this land it
    holds 2 id-prefixed files and 1 declared value; the doc claims 5 and 9, so both figures
    disagree. The advisory must reach the caller — the agent in the turn that caused the drift
    — and the row, which is what a later owed-check pass reads without re-deriving anything.
    """
    _census_doc(tmp_path, monkeypatch, declared=5, files=9)
    (vault / "autonomy" / "2-new.md").write_text(CENSUS_TASK_TEXT, encoding="utf-8")

    out = V.land(["autonomy/2-new.md"], "task(#0): roster a new job")

    assert out["ok"] is True, f"the advisory refused the land: {out}"
    assert out["commit"], out
    advisory = out.get("census_advisory")
    assert advisory, f"no advisory in the outcome, though the doc claims 5 and 9: {out}"
    assert "returns 5 values across the 9 id-prefixed task files" in advisory, advisory
    assert "1 declared values across 2" in advisory, advisory
    row = _events("vault_land")[-1]
    assert row["ok"] is True, row
    assert row.get("census_advisory") == advisory, (
        f"the row and the outcome disagree:\n{row}\n{out}")
    assert "rejected" not in out, out


def test_a_land_creating_a_task_file_in_sync_carries_no_census_key(vault, tmp_path, monkeypatch):
    """The same door, the same new file, the figures agreeing: no key at all, not an empty one.

    The key's ABSENCE is what makes the ledger answerable — "did that land leave the doc's
    figures behind?" has to be a lookup, not a parse of an empty string — and the same
    discipline the row already follows for `witness_findings`, `skill_gate` and `skill_body`.
    The doc here states 1 declared value across 2 id-prefixed files, which is exactly what the
    board holds once `2-new.md` (the only file that declares a skill) is committed.
    """
    _census_doc(tmp_path, monkeypatch, declared=1, files=2)
    (vault / "autonomy" / "2-new.md").write_text(CENSUS_TASK_TEXT, encoding="utf-8")

    out = V.land(["autonomy/2-new.md"], "task(#0): roster a new job")

    assert out["ok"] is True, out
    assert "census_advisory" not in out, out
    assert "census_advisory" not in _events("vault_land")[-1], _events("vault_land")[-1]


def test_a_land_that_creates_no_task_file_says_nothing_about_the_census(vault, tmp_path,
                                                                       monkeypatch):
    """Two ways to create nothing, and neither is allowed to print a census claim.

    A skill edit and an EDIT to an existing task file both leave the board's counts alone: the
    census counts files, not touches, so warning about figures that did not move would train a
    reader to ignore the line. The second path is the one that could lie — the file is named
    `autonomy/<digits>-*.md`, so a rule keyed on the pathname alone would fire on it.
    """
    _census_doc(tmp_path, monkeypatch, declared=99, files=99)
    (vault / "skills" / "foo" / "SKILL.md").write_text(
        "---\nname: foo\n---\n# foo\n\nchanged\n", encoding="utf-8")
    out = V.land(["skills/foo/SKILL.md"], "skills: touch a runbook")
    assert out["ok"] is True, out
    assert "census_advisory" not in out, out

    (vault / "autonomy" / "1-task.md").write_text(
        SEED_TASK_TEXT + "\nA step the round added.\n", encoding="utf-8")
    out2 = V.land(["autonomy/1-task.md"], "task(#1): edit an existing job")
    assert out2["ok"] is True, out2
    assert "census_advisory" not in out2, out2


# ──── #4974: a first arm may not cross the round's own unwritten code half ─────
#
# The vault half of a round commits the instant it is asked; the repo half waits for its
# gate. #115 measured the gap at 8 minutes to a dispatch and 34 minutes to the code that
# dispatch needed, and graded_fail said so (`No module named
# scripts.maintenance.witness_naming_journal`). What arms the dispatch is the FIRST ARM —
# `status: draft -> up_next` on a file that has never run — because a first arm is due on
# sight. `next_run` is NOT that lever and is not made one here: `_is_task_due` never reads
# it (app/autonomy.py:3224, stated at app/autonomy.py:3169-3175 and
# architecture/autonomy-jobs.md:2527, re-measured in this item's triage), which is why the
# item's original `next_run:` requirement is dropped rather than implemented, and why
# `test_the_bound_is_not_a_next_run_requirement` below asserts the drop.
#
# Every node in this section stubs ONE seam — `round_worktree_for_session`, the resolver
# that answers "which checkout does this session's round own" — and drives the real
# `validate()`/`land()` above it. The stub is the boundary: the resolver reads a session
# record through `app.session_cwd`, which a test cannot honestly write for a round that
# does not exist, and `test_the_bound_shares_the_resolver_the_assertion_door_uses` pins
# that the door shares the resolver rather than inventing a second notion of "round".

ROUND_TASK_DRAFT = ("---\nid: 1\nstatus: draft\n---\n\n" + CONTRACT + "\n\n# task\n")
ROUND_TASK_ARMED = ("---\nid: 1\nstatus: up_next\n---\n\n" + CONTRACT + "\n\n# task\n")
ROUND_TASK_ARMED_FUTURE_RUN = (
    "---\nid: 1\nstatus: up_next\nnext_run: '2099-01-01T00:00:00+00:00'\n---\n\n"
    + CONTRACT + "\n\n# task\n")
ROUND_TASK_ARMED_WEEKLY = ("---\nid: 1\nstatus: up_next\nfrequency: weekly\n---\n\n"
                           + CONTRACT + "\n\n# task\n")


def _round_repo(tmp_path, *, with_code: bool, staged: str = "committed") -> str:
    """A stand-in for a self-modification round's repo checkout, as a git repo.

    `with_code=False` leaves a clean checkout holding only the commit the branch forked
    from — which is what a vault-only round's checkout looks like at the moment its agent
    lands a task file. `with_code=True` puts a module in the round's diff, in the state
    named by `staged`: "committed" on the round's branch, or "untracked" (the state a
    vault land is actually made in — the code is written, the commit is not).
    """
    root = tmp_path / "round-repo"
    root.mkdir()

    def g(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                       text=True, check=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "round@lloyd.local")
    g("config", "user.name", "round")
    (root / "app").mkdir()
    (root / "app" / "already_landed.py").write_text("LANDED = 1\n", encoding="utf-8")
    g("add", "-A")
    g("commit", "-q", "-m", "the commit this round forked from")
    g("checkout", "-q", "-b", "automod/SM_20261207_000000")
    if with_code:
        (root / "scripts").mkdir()
        (root / "scripts" / "witness_journal.py").write_text("NEW = 2\n", encoding="utf-8")
        if staged == "committed":
            g("add", "-A")
            g("commit", "-q", "-m", "the code half the task file's command names")
    return str(root)


def _arm_as_round(tmp_path, monkeypatch, body: str, *, repo: "str | None"):
    """Land `body` as the first arm of task 1, with the round resolver answering `repo`.

    Returns `(validate_errors, land_result, repo_head_count_before_and_after)`. One
    helper because all five clause nodes differ only in the bytes and in what the
    resolver says, and the assertions that must NOT change between them (the vault is
    committed once on a refusal; the file keeps its old bytes) are worth stating once.
    """
    vault = _never_armed_task_vault(tmp_path, monkeypatch)
    (vault / TASK_REL).write_text(body, encoding="utf-8")
    monkeypatch.setattr(V, "GRADER", None)  # the module's own default reader
    from app.harness import bench_authoring as BA
    monkeypatch.setattr(BA, "round_worktree_for_session",
                        lambda sid, sessions_dir=None: repo)
    before = int(git(vault, "rev-list", "--count", "HEAD").stdout.strip())
    errors, _ = V.validate([TASK_REL])
    # `land()` RAISES on a refusal — `agent_mcp/automod.py` is what turns that exception
    # into the `{ok: False, validation_errors: [...]}` the tool returns — so a refusal has
    # to be caught here rather than read off a return value, and the point of calling
    # `land()` at all is the assertion every caller of this helper gets for free: the
    # vault's own history did not move.
    try:
        res = V.land([TASK_REL], "#4974: arm the task the round built", item_id=4974)
    except V.VaultRoundError as exc:
        res = {"ok": False, "raised": str(exc)}
    after = int(git(vault, "rev-list", "--count", "HEAD").stdout.strip())
    return errors, res, (before, after), vault


def test_a_round_whose_diff_carries_repo_code_cannot_land_the_first_arm(tmp_path,
                                                                       monkeypatch):
    """Clause 1: the refusal names the file, the fix, and the reason it is not a timestamp.

    Asserted through `land()` as well as `validate()` for #3464's reason: a predicate that
    refuses while the lane still commits would satisfy the first assertion and change
    nothing for the fleet.
    """
    repo = _round_repo(tmp_path, with_code=True)
    errors, res, commits, vault = _arm_as_round(tmp_path, monkeypatch,
                                                ROUND_TASK_ARMED, repo=repo)
    assert len(errors) == 1, errors
    why = errors[0]
    assert TASK_REL in why, why
    assert "land the file at `status: draft`" in why.lower(), \
        f"refused without being told the shape that WOULD land: {why}"
    assert "scripts/witness_journal.py" in why, \
        f"the refusal must name what the round still owes: {why}"
    # The reason is the ARM, and the reason the item's own prescription is not the reason.
    assert "due on sight" in why.lower(), why
    assert "_is_task_due" in why and "never reads next_run" in why, \
        f"a refusal that does not say why a future next_run would not have helped " \
        f"leaves the next agent to re-propose it: {why}"
    assert "#115" in why, f"the measured case belongs in the refusal: {why}"

    assert res["ok"] is False
    assert TASK_REL in res["raised"], res
    assert commits[0] == commits[1], \
        "a refused land must not commit the vault — the lander reverts, and a commit " \
        "here would have armed the task in history even though the call said no"
    # The refusal reverts the path, so the vault file is left at `status: draft` — the
    # exact shape the message tells the agent to land. A refusal that left armed bytes on
    # disk would arm the task on the NEXT land of anything else in this vault.
    assert "status: draft" in (vault / TASK_REL).read_text(encoding="utf-8")
    head = git(vault, "show", f"HEAD:{TASK_REL}").stdout
    assert "status: draft" in head, head


def test_the_first_arm_still_lands_for_a_vault_only_round(tmp_path, monkeypatch):
    """Clause 2: #3464's hand-down is not narrowed — no repo file, the arm lands as bytes.

    This is the node that keeps the bound a CONDITIONAL and not the blanket eight items
    could not get written. A vault-only round is the common case (#100, #103, #1684's
    weekly records): if it had to land at `draft` too, the fix would have reintroduced the
    thing #3464 removed, and the eight items' argument would be true again.
    """
    repo = _round_repo(tmp_path, with_code=False)
    errors, res, commits, vault = _arm_as_round(tmp_path, monkeypatch,
                                                ROUND_TASK_ARMED, repo=repo)
    assert errors == [], errors
    assert res["ok"] is True, res
    assert commits[1] == commits[0] + 1
    shown = git(vault, "show", f"{res['commit']}:{TASK_REL}").stdout
    assert "status: up_next" in shown, shown


def test_a_session_that_resolves_to_no_round_worktree_lands_the_arm(tmp_path,
                                                                   monkeypatch):
    """The resolver's None is the ordinary case and must not be refused.

    An attended land, a non-round agent's vault change, a subagent — all take this route
    daily through the same function, and `_round_worktree_cwd` deliberately never falls
    back to `os.getcwd()`. Refusing None would refuse the fleet to protect one race.
    """
    errors, res, _commits, _vault = _arm_as_round(tmp_path, monkeypatch,
                                                 ROUND_TASK_ARMED, repo=None)
    assert errors == [], errors
    assert res["ok"] is True, res


def test_an_uncommitted_code_half_refuses_the_first_arm_too(tmp_path, monkeypatch):
    """The mid-flight state the race actually happens in: written, not committed.

    A reader that diffed only committed history would call this round vault-only — and
    #115 is exactly a round whose vault half landed while its code half had not even been
    committed yet (the code landed 34 minutes later in `28232ea2d`).
    """
    repo = _round_repo(tmp_path, with_code=True, staged="untracked")
    errors, res, _commits, _vault = _arm_as_round(tmp_path, monkeypatch,
                                                 ROUND_TASK_ARMED, repo=repo)
    assert len(errors) == 1, errors
    assert "scripts/witness_journal.py" in errors[0], errors[0]
    assert res["ok"] is False


def test_the_bound_is_not_a_next_run_requirement(tmp_path, monkeypatch):
    """The item's original prescription, asserted as NOT built: a future `next_run` buys
    nothing, because the guard fires on the arm and `next_run` gates no dispatch.

    #4974 as filed asked for land-time validation of `next_run:` and a clause that a future
    one dispatches unchanged. Triage measured that a never-run `up_next` task is due on
    sight with `next_run` absent, six hours ahead and six hours behind alike, so that
    requirement would have let #115 dispatch byte-for-byte unchanged. It is dropped; this
    node is the drop, and it is why the file is refused with a `next_run:` three orders of
    magnitude in the future.
    """
    repo = _round_repo(tmp_path, with_code=True)
    errors, res, _commits, _vault = _arm_as_round(tmp_path, monkeypatch,
                                                 ROUND_TASK_ARMED_FUTURE_RUN, repo=repo)
    assert len(errors) == 1, errors
    assert res["ok"] is False
    assert "next_run" in errors[0], \
        f"the refusal should say the timestamp is not the issue: {errors[0]}"
    # And nothing in the guard reads the field, so no future value can satisfy it.
    import inspect as _inspect
    assert "next_run" not in _inspect.getsource(V._first_arm_errors)
    assert "next_run" not in _inspect.getsource(V._repo_code_changes)


def test_the_bound_falls_on_the_first_arm_and_on_no_other_move(tmp_path, monkeypatch):
    """The bound is one move wide; the states around it keep their current answers.

    Tested against the guard directly because each state needs a different HEAD, and the
    lane-level versions of three of them already exist in this file
    (`test_a_round_that_resends_the_same_armed_status_is_accepted`,
    `test_the_first_arm_is_refused_when_the_task_declares_a_park`,
    `test_the_first_arm_does_not_let_the_round_move_the_cadence_too`). What is new is that
    each of those now runs with a repo-carrying round behind it: if the bound leaked past
    the first arm, one of these answers flips.

    A `draft -> done` completion staying silent matters most of all: `done` is what an
    engine writes when it finishes a task, and a bound that caught it would strand
    completions on rounds that also touch code.
    """
    from app.harness import bench_authoring as BA
    repo = _round_repo(tmp_path, with_code=True)
    monkeypatch.setattr(BA, "round_worktree_for_session",
                        lambda sid, sessions_dir=None: repo)
    draft = {"id": 1, "status": "draft"}
    armed = {"id": 1, "status": "up_next"}

    # `up_next` is the ONLY status policy's predicate treats as a first arm, so `queued`
    # is not this guard's move either — the rail's cadence loop refuses it as a
    # dispatch-affecting change, which is what `test_a_round_that_moves_an_existing_task_s_
    # status_is_refused_by_name` already pins. Asserted here so the boundary is stated as
    # "exactly policy's first arm", not as "whatever status looks dispatchable to me".
    refused = {"draft -> up_next": {"status": "up_next"}}
    for label, new_fm in refused.items():
        errors = V._first_arm_errors(TASK_REL, draft, new_fm, "SM_round")
        assert len(errors) == 1, (label, errors)
        assert TASK_REL in errors[0] and "first-arms" in errors[0], (label, errors[0])

    allowed = {
        "resubmit of an already-armed status": (armed, armed),
        "armed file re-writing its cadence": (armed, {"status": "up_next",
                                                      "frequency": "weekly"}),
        "the engine completing its own task": (armed, {"status": "done"}),
        "a creation, whose front matter is absent at HEAD": ({}, {"status": "up_next"}),
        "a draft staying draft": (draft, draft),
        "draft -> queued, which policy does not call an arm": (draft, {"status": "queued"}),
    }
    for label, (old_fm, new_fm) in allowed.items():
        assert V._first_arm_errors(TASK_REL, old_fm, new_fm, "SM_round") == [], label

    # A first arm whose file declares a park is the policy predicate's refusal, not this
    # one's: `first_arm_allowed` answers False, so the rail's cadence loop reports it and
    # this guard never sees it. Asserted by the pair of nodes this one cites.
    parked = {"status": "up_next", "parked": "Alan's ruling"}
    from app.harness.policy import first_arm_allowed
    assert first_arm_allowed("autonomy/1-task.md", draft, parked) is False


def test_a_round_whose_repo_diff_cannot_be_read_is_refused_and_says_so(tmp_path,
                                                                      monkeypatch):
    """Fail CLOSED where the round is known and its git is not readable.

    Asymmetrical with the node above on purpose: a session that resolves to no worktree is
    not a round and refusing it would cost the fleet, whereas a session that IS a round and
    whose git cannot be read is a round that may be mid-commit. The cheaper error is one
    agent re-landing at `draft`; the expensive one is another graded_fail.
    """
    not_a_repo = tmp_path / "sm_20261207_000000" / "home" / "lloyd"
    not_a_repo.mkdir(parents=True)
    errors, res, _commits, _vault = _arm_as_round(tmp_path, monkeypatch,
                                                 ROUND_TASK_ARMED, repo=str(not_a_repo))
    assert len(errors) == 1, errors
    assert "could not be read" in errors[0], errors[0]
    assert "not a git checkout" in errors[0], errors[0]
    assert res["ok"] is False


def test_the_bound_shares_the_resolver_the_assertion_door_uses(tmp_path):  # noqa: ARG001
    """Structural: one notion of "this session is a round", and policy is not asked again.

    Three things have to stay true for the guard to keep meaning what it claims:
      * it asks `bench_authoring.round_worktree_for_session` — the same resolution the
        assertion-table door (#3870 clause 3) makes, so a session cannot be a round to one
        door and not to the other;
      * `schedule_state_errors` keeps its old single-argument call shape, which is what
        lets `agent_mcp`'s and `builtin_fs`'s routes be untouched by this change;
      * the policy predicate stays lane-blind: it never heard of a session, so the
        `vault_write` and `builtin_fs` doors physically cannot be narrowed by this diff.
    """
    import ast as _ast
    import inspect as _inspect

    src = _inspect.getsource(V._repo_code_changes)
    assert "round_worktree_for_session" in src
    # Asserted on the parsed CALL graph, not on the text: both functions' docstrings
    # deliberately say `os.getcwd()` out loud to explain why they do not use it, and a
    # textual ban would be a ban on the explanation.
    for fn in (V._repo_code_changes, V._first_arm_errors):
        tree = _ast.parse(_inspect.getsource(fn))
        calls = []
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Call):
                calls.append(_ast.unparse(node.func))
        assert not [c for c in calls if "getcwd" in c], (fn.__name__, calls)

    params = list(_inspect.signature(V.schedule_state_errors).parameters)
    assert params[:2] == ["paths", "session_id"], params
    assert _inspect.signature(V.schedule_state_errors).parameters["session_id"
                                                                 ].default is None

    from app.harness.policy import first_arm_allowed
    policy_src = _inspect.getsource(first_arm_allowed)
    for not_mine in ("session", "worktree", "lloyd-work", "bench"):
        assert not_mine not in policy_src, \
            f"the shared predicate learned about {not_mine}: the bound must be the " \
            f"round lane's own, or every lane is narrowed (#3464's grant dies)"


def test_the_round_contract_carries_the_draft_first_clause():
    """Clause 5, read across the boundary: the contract a round runs on says the rule.

    The bound is mechanical in `schedule_state_errors`, and a bound the agent cannot read is
    a bound it discovers by being refused mid-land. So the sentence is pinned where the
    refusal's own words are pinned: it must state the SHAPE that lands (`status: draft`),
    the CONDITION that closes the window (once that code is on disk), and the scope (a round
    that also changes `~/lloyd`) — plus that `next_run:` is not the lever, since a contract
    that omitted that would send the next round to implement the item's original
    prescription.

    Read from the LIVE vault rather than the repo: skill bodies are not git-tracked
    (`tests/test_skill_files_are_valid_skills.py`'s own header says so), so no repo-side
    assertion could reach this text. `tests/conftest.py`'s autouse fixture points
    `LLOYD_VAULT` at the real vault and makes a test that would write it refuse instead,
    which is what makes this a read of the vault the land actually validates against. The
    node is skipped-shaped-not: a missing file is a failure here, because the clause and the
    guard land in the same item.
    """
    from app.paths import vault_root

    skill = vault_root() / "skills" / "automod-change-own-code" / "SKILL.md"
    assert skill.is_file(), f"{skill} is not readable, so the contract cannot be pinned"
    text = skill.read_text(encoding="utf-8")

    assert "lands at `status: draft`" in text, \
        "the contract does not name the shape that lands"
    assert "armed\nonly once that code is on disk" in text or \
           "armed only once that code is on disk" in text, \
        "the contract does not say when the arm is allowed"
    assert "changes `~/lloyd`" in text, \
        "the contract does not scope the rule to a round that also changes the repo"
    assert "`next_run:` gates nothing" in text, \
        "the contract must close the door the item's original prescription came in through"
    # A vault-only round must not read this as a blanket.
    assert "A vault-only round arms directly" in text, \
        "the contract would tell a vault-only round to park its cadence, which is the " \
        "thing #3464's eight items refused"


async def test_the_first_arm_refusal_crosses_the_land_tool_boundary(tmp_path, monkeypatch):
    """Clause 2: the bound sits on the path the tool walks, not on a parameter it is handed.

    `agent_mcp/automod.py` takes the calling turn's session from `_task_registry`'s
    contextvar and passes it to `VR.land(session_id=...)`, which passes it to
    `validate(paths, session_id)` — so round identity is never an argument the caller may
    leave out, and the minimal legal call (`paths` plus a `message`) is refused exactly as
    a fully-attributed one. Driving `AM.call_tool` is what makes this clause's assertion:
    every node above calls `V.land()` or `V.validate()` directly, which only proves the
    function honours a parameter somebody handed it. The sibling precedent for what counts
    as crossing this seam is `test_the_witness_finding_survives_the_mcp_tool_boundary` —
    the real handler, with only the IV gate stubbed.
    """
    import inspect
    import json

    import agent_mcp.automod as AM
    from agent_mcp import _task_registry

    vault = _never_armed_task_vault(tmp_path, monkeypatch)
    (vault / TASK_REL).write_text(ROUND_TASK_ARMED, encoding="utf-8")
    monkeypatch.setattr(V, "GRADER", None)  # the module's own default reader
    from app.harness import bench_authoring as BA
    monkeypatch.setattr(BA, "round_worktree_for_session",
                        lambda sid, sessions_dir=None: _round_repo(tmp_path, with_code=True))
    monkeypatch.setattr(AM, "_inner_voice_gate", lambda action: None)
    before = int(git(vault, "rev-list", "--count", "HEAD").stdout.strip())

    token = _task_registry.current_session_id.set("20261208_002508_round")
    try:
        # No item_id, no ack, nothing that could carry a round identity: only the two
        # required arguments. The refusal has to arrive anyway.
        payload = json.loads((await AM.call_tool("automod_vault_land", {
            "paths": [TASK_REL],
            "message": "#4974: arm the task whose module this round has not committed"}))
            .content[0].text)
    finally:
        _task_registry.current_session_id.reset(token)

    assert "error" in payload, f"the tool boundary answered ok: {payload}"
    err = payload["error"]
    assert TASK_REL in err, f"the refusal does not name the file: {err}"
    assert "Land the file at `status: draft`" in err, \
        f"the refusal does not say the shape that lands: {err}"
    after = int(git(vault, "rev-list", "--count", "HEAD").stdout.strip())
    assert after == before, "the tool refused and the vault committed anyway"

    # And the arm is inert-proof the other way too: no handler in this module reads a
    # session out of its arguments, so omitting (or spoofing) a parameter cannot turn the
    # bound off — the only route in is the contextvar the harness sets for the turn.
    assert 'arguments.get("session_id")' not in inspect.getsource(AM), \
        "a lane that trusts a caller-supplied session id makes the bound optional"


# --------------------------------------------------------------------------- #
# #5009: the serial re-ask is drawn over the failing NODES, and a probe that
# finishes its draws says `checked` instead of always `skipped`.
#
# The measurement that owns these nodes is in the item: over every `vault_land`
# row in `~/.local/state/lloyd-automod/promotions.jsonl` carrying a `guards`
# dict — 185 rows, 2026-11-24T09:29:42Z to 2026-12-08T15:55:37Z — `guards.state`
# is `"skipped"` on ALL 185 and `"checked"` on NONE. The probe that reddened
# main (item 5006, vault commit `d4494057c`, row `created_at
# 2026-12-08T15:25:55Z`) spent 627.5 s of its 900.0 s budget on the candidate
# draw over 370 files / 16,563 nodes, leaving 271.4 s, which `_draw_allowance`
# split into two ~135 s serial draws — each of which was handed the 84 failing
# nodes collapsed into their 22 WHOLE FILES and re-run serially. Two draws at
# 133.6 s and 133.5 s, both unfinished, both `ran: 0`, and the land committed.
# --------------------------------------------------------------------------- #


def test_the_re_ask_hands_pytest_the_failing_node_ids_on_its_argv(monkeypatch, tmp_path):
    """#5009 clause 1, at the boundary the child is actually spawned over.

    `_run_selection` is the only place the pytest command line is built, and after
    #5009 its `files` parameter carries node ids for the serial re-ask. What a fake
    of `_run_selection` cannot show is that pytest is handed
    `tests/test_guard.py::test_the_prose_states_the_count_the_script_prints` rather
    than the file around it, so this records `subprocess.Popen` the way
    `test_the_proposed_vault_run_gets_the_gates_worker_count_on_its_argv` does and
    reads the argv.

    The two denominators are asserted beside it because they are what the ledger row
    now reports per draw: this command line names TWO targets inside ONE file, which is
    the whole cost difference — the store-37 re-ask was 84 targets over 22 files asked
    as 22 files, i.e. thousands of nodes re-run to adjudicate dozens.
    """
    cmds: list[list[str]] = []

    class OnePassRun:
        pid = 4321
        returncode = 0

        def communicate(self, timeout=None):
            return "collected 2 items\n2 passed in 0.2s\n", ""

    monkeypatch.setattr(VG.subprocess, "Popen",
                        lambda cmd, **kw: (cmds.append([str(c) for c in cmd]),
                                           OnePassRun())[1])
    r = VG._run_selection(Path(sys.executable), tmp_path,
                          [COUNT_NODE, PINNED_NODE],
                          tmp_path / "vault", tmp_path / "data", None, 30.0, 1)

    pytest_cmds = [c for c in cmds if "pytest" in c]
    assert len(pytest_cmds) == 1, f"the probe launched {len(pytest_cmds)} children: {cmds}"
    argv = pytest_cmds[0]
    assert argv[-2:] == [COUNT_NODE, PINNED_NODE], (
        f"the re-ask did not put the failing node ids on the command line: {argv}")
    assert "::" in argv[-1] and "::" in argv[-2], (
        "a re-ask argument that is only a path re-runs the whole file, which is the "
        "draw this clause removes")
    assert r["targets"] == 2 and r["files"] == 1, (
        f"`targets` is the arguments named and `files` the distinct files they live in: {r}")


def test_the_serial_re_ask_is_drawn_over_the_failing_nodes_not_their_files(
        tmp_path, monkeypatch, vault, guard_tree):
    """#5009 clause 1 through `agreement`, plus the two shapes that keep file scope.

    `_budget_runs` returns the argument list of every serial proposed-side draw, so
    this is the probe's own decision — not a fake's — read off the calls it made.

    Three shapes, because file scope is not gone, it is demoted to a fallback:
      * the failing ids go out as ids (the normal case, and the one that had been
        costing 22 whole files);
      * a failure set whose ids carry no `::` part — the gate's `_failed_node_ids`
        also emits bare `ERROR tests/test_x.py` lines for a file that will not
        collect — passes through as the FILE argument it already is, dropping nothing;
      * a set past `RE_ASK_MAX_NODES` (the 12,503-node broken-tree family) falls back
        to the file-scoped re-ask the file ceiling still bounds, rather than being
        handed a 12,503-argument command line.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"

    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 2.0,
                                                   "failed": [SEEN_A, SEEN_B]},
                            re_ask=[{"seconds": 1.0, "failed": []},
                                    {"seconds": 1.0, "failed": []}],
                            queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert len(re_asked) == VG.PROPOSED_DRAWS, re_asked
    assert re_asked[0] == [SEEN_A, SEEN_B], (
        f"the re-ask was not launched over the failing node ids: {re_asked[0]}")
    assert rep["retry_scope"] == "node", rep["retry_scope"]

    # A collection error names a file and nothing finer: the bare id must survive as
    # the file argument, not be dropped into an empty command line.
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 2.0,
                                                   "failed": ["tests/test_guard.py"]},
                            re_ask=[{"seconds": 1.0, "failed": []},
                                    {"seconds": 1.0, "failed": []}],
                            queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert re_asked[0] == ["tests/test_guard.py"], re_asked[0]

    # Past the node cap the question is too wide to ask node by node, and what the
    # probe falls back to is the file-scoped re-ask — MORE work per draw, so a node
    # can only be dismissed more easily, never refused more easily.
    with monkeypatch.context() as m:
        m.setattr(VG, "RE_ASK_MAX_NODES", 2)
        re_asked = _budget_runs(monkeypatch, parallel={"seconds": 2.0, "failed": [
                                    "tests/test_guard.py::a", "tests/test_guard.py::b",
                                    "tests/test_guard2.py::c"]},
                                re_ask=[{"seconds": 1.0, "failed": []},
                                        {"seconds": 1.0, "failed": []}],
                                queue_wait_s=0.0)
        rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert rep["retry_scope"] == "file", rep["retry_scope"]
    assert re_asked[0] == ["tests/test_guard.py", "tests/test_guard2.py"], re_asked[0]


def test_a_node_that_wins_the_file_scoped_witness_draw_is_a_flake_not_a_refusal(
        tmp_path, monkeypatch, vault, guard_tree):
    """#5009 clause 2: narrowing the first draw must not drop #2283's witness.

    #2283's rule is that a node is a disagreement only after a draw over its WHOLE
    FILE at the vault as proposed also loses it — four lands were refused on two nodes
    whose whole world is `tmp_path`, over a file no test in the tree reads. Node-scope
    the first draw and that witness has to be put back on purpose, so this pins both
    edges of it:

      * the draw after the node draw IS the file draw: its argument list is every file
        the failures name, not a single node id;
      * a node that loses the node draw and wins the file draw is dismissed under
        `flake_only_failures` (it lost some but not every proposed draw) and the probe
        refuses nothing.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 2.0, "failed": [SEEN_A]},
                            re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                                    {"seconds": 1.0, "failed": []}],
                            queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert len(re_asked) == VG.PROPOSED_DRAWS, re_asked
    assert re_asked[1] == ["tests/test_guard.py"], (
        "the second proposed-side draw is #2283's file-scope witness over the files of "
        f"the nodes still standing, not another node draw: {re_asked[1]}")
    assert rep["refuse"] is False, rep["reason"]
    assert rep["flake_only_failures"] == [SEEN_A], rep


def test_a_node_that_loses_the_file_draw_too_is_the_only_kind_that_refuses(
        tmp_path, monkeypatch, vault, guard_tree):
    """#5009 clause 2's other edge: the file draw still has to be able to refuse.

    The same node, losing the node draw AND the file-scope witness draw, is confirmed
    against the vault as proposed, goes on to the pre-land baseline, and — passing
    there — is this land's to answer. If the narrowing had made a disagreement cheaper
    to reach than #2283 allows, this is the node that would notice.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"
    re_asked = _budget_runs(monkeypatch, parallel={"seconds": 2.0, "failed": [SEEN_A]},
                            re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                                    {"seconds": 1.0, "failed": [SEEN_A]}],
                            base=[{"seconds": 1.0, "failed": []}],
                            queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert re_asked[1] == ["tests/test_guard.py"], re_asked[1]
    assert rep["proposed_runs"] == VG.PROPOSED_DRAWS, rep
    assert rep["refuse"] is True, rep["reason"]
    assert rep["nodes"] == [SEEN_A], rep["nodes"]


def test_a_probe_that_finishes_its_draws_returns_checked_whatever_they_say(
        tmp_path, monkeypatch, vault, guard_tree):
    """#5009 clause 3: `checked` has to be an outcome the probe can reach.

    `guards.state == "checked"` has occurred on 0 of the 185 landed rows that carry a
    `guards` dict; every one of them is a `skipped`, and the ones that reddened main
    for every round gating behind them were the budget-short shape this round narrows.
    A probe whose serial draws completed must therefore report a verdict, and it must
    do so for both dismissals the tree already knows how to make — a failure that is
    parallelism alone, and a failure that is the box rather than the land:

      * every failure loses only the parallel run: `checked`, nothing refused, the
        ids named under `parallel_only_failures`;
      * every failure loses the proposed draws AND the pre-land draws: `checked`,
        nothing refused, the ids named under `pre_existing`.

    `proposed_runs >= VG.PROPOSED_DRAWS` is asserted in both because the clause is
    about the probe finishing its question, not about which answer it came to.
    """
    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"

    _budget_runs(monkeypatch, parallel={"seconds": 2.0, "failed": [SEEN_A, SEEN_B]},
                 re_ask=[{"seconds": 1.0, "failed": []},
                         {"seconds": 1.0, "failed": []}],
                 queue_wait_s=0.0)
    dismissed = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert dismissed["state"] == "checked", dismissed["reason"]
    assert dismissed["proposed_runs"] >= VG.PROPOSED_DRAWS, dismissed["proposed_runs"]
    assert dismissed["refuse"] is False, dismissed["reason"]
    assert dismissed["parallel_only_failures"] == [SEEN_A, SEEN_B], dismissed

    _budget_runs(monkeypatch, parallel={"seconds": 2.0, "failed": [SEEN_A]},
                 re_ask=[{"seconds": 1.0, "failed": [SEEN_A]},
                         {"seconds": 1.0, "failed": [SEEN_A]}],
                 base=[{"seconds": 1.0, "failed": [SEEN_A]},
                       {"seconds": 1.0, "failed": [SEEN_A]}],
                 queue_wait_s=0.0)
    pre_existing = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert pre_existing["state"] == "checked", pre_existing["reason"]
    assert pre_existing["proposed_runs"] >= VG.PROPOSED_DRAWS, pre_existing
    assert pre_existing["baseline_runs"] >= VG.BASELINE_DRAWS, pre_existing
    assert pre_existing["refuse"] is False, pre_existing["reason"]
    assert pre_existing["pre_existing"] == [SEEN_A], pre_existing


def test_a_land_over_failures_it_saw_names_them_on_the_row_loudly(
        tmp_path, monkeypatch, vault, guard_tree):
    """#5009 clause 4: the skip that committed over seen failures is loud on the row.

    #3925 left this shape marker-free and pinned it that way, on the reasoning that a
    draw which judged 12,000 nodes should not claim it judged nothing. The rows say the
    excluded shape is not the exception: all 185 landed `guards` dicts are this shape or
    its neighbour, and the reader who did not know to look for `unadjudicated` saw a
    `skipped` with no loud key beside an `ok: true` and a commit sha.

    Both hops are asserted, because the clause is about the row: the report carries
    `heavy_rung_verdict` beside `unadjudicated_count`, and `_guards_row` writes both to
    the ledger row and the dict `land()` returns. The string has to say WHICH verdict is
    missing — it must not claim no draw was launched, since one was, and it did judge.
    """
    import scripts.automod.vault_round as VR

    _disagreement_vault(vault)
    ledger = tmp_path / "no-ledger-here.jsonl"
    _budget_runs(monkeypatch, parallel={"seconds": 296.0, "failed": [SEEN_A, SEEN_B]},
                 queue_wait_s=0.0)
    rep = _probe_here(tmp_path, guard_tree, vault, budget_ledger=ledger)
    assert rep["state"] == "skipped" and rep["refuse"] is False, rep
    assert rep["candidate"]["ran"] >= 1, rep["candidate"]
    assert rep["unadjudicated"] == [SEEN_A, SEEN_B], rep
    mark = rep["heavy_rung_verdict"]
    assert mark.startswith("no heavy-rung verdict"), mark
    assert "2 failure(s) it SAW" in mark, mark
    assert "no test draw" not in mark, "a draw WAS launched; the key must say which"
    # `_guards_row` returns the guards dict itself; the `guards` key is what `land()`
    # wraps it in, and what the ledger row and the tool result carry.
    g = VR._guards_row(rep)
    assert g["unadjudicated_count"] == 2, g
    assert g["heavy_rung_verdict"] == mark[:400], g
    assert json.loads(json.dumps({"guards": g}))["guards"]["heavy_rung_verdict"] == \
        mark[:400], "the tool result is a JSON dump of this dict"


# ── #5046: a strand check that could not run is a fact about the run, not a terminal ──
#
# `land()` gets two answers out of `LSF.findings` and only one of them used to survive
# the process. A refusal books a `vault_land` row carrying `strand_refusals`; an UNREAD
# check printed one line to stderr and committed anyway. That stderr is `logs/mcp.err`:
# rotated at 10 MB, indexed by no store, and invisible to the one watch that reads the
# file — `agent-services/guardian/logtail.py` counts only lines whose parsed level is
# ERROR/CRITICAL plus tracebacks, and this sentence parses to neither. Measured at
# triage: `grep -c 'strand_refusals'` over `promotions.jsonl` → 1,
# `grep -c 'strand check unavailable'` over the same file → 0. The refusal side was
# durable and the unread side was a line nobody reads.
#
# The row is added BESIDE the print, not instead of it, and the last node below asserts
# the print — a durable record that launders "I could not look" out of the terminal is a
# worse instrument than the terminal.
#
# The fixture takes the same seam the #4069 clock-rung analogue takes: `LSF.findings`
# answers the pair `(refusal_lines, why_unread)`, and a non-empty `why_unread` means the
# matcher did not run at all. Nothing here asserts WHY: the one real occurrence in the
# retained log named an ImportError for a symbol that resolves at HEAD today, so this is
# an observability change, not a fix for a live failure.

STRAND_UNREAD_WHY = ("ledger strand check unavailable: memory_ledger.py: ImportError: "
                     "cannot import name 'index_bounds_apply' from 'app.memory_ceiling'")


@pytest.fixture
def unread_strand_land(vault, capsys, monkeypatch):
    """One land whose ledger-strand matcher could not run, plus its three witnesses.

    Three witnesses returned together because every clause below is about the SAME run:
    a land that books the reason but never commits, and a commit that books nothing, are
    the two halves of the asymmetry this item exists to close.
    """
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], STRAND_UNREAD_WHY))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note while the strand check cannot run")
    return {"note": note, "out": out, "err": capsys.readouterr().err,
            "row": _events("vault_land")[-1]}


def test_an_unread_strand_check_lands_anyway_and_books_no_refusal(vault,
                                                                  unread_strand_land):
    """#5046 clause 1: recording blindness must not turn it into a block.

    The shipped guard commits on an unread check because the alternative is a landing
    that cannot land because its own instrument is missing — the reason the comment above
    the print states, and the choice this round executes rather than relitigates. So the
    unread branch still commits (`ok: True`, the staged path in HEAD) and still writes no
    `strand_refusals` key: that key means "the matcher refused this land", and reusing it
    for a matcher that never ran would make both counts unreadable at once.
    """
    run = unread_strand_land
    assert run["out"]["ok"] is True, run["out"]
    assert run["note"] in _head_paths(vault), _head_paths(vault)
    row = run["row"]
    assert row["ok"] is True, row
    assert "strand_refusals" not in row, (
        "an unread check is not a refusal: booking it under the refusal key would make "
        "the guard fail-closed and leave no way to tell the two states apart")


def test_an_unread_strand_check_names_its_reason_on_the_row(unread_strand_land):
    """#5046 clause 2: the matcher's own reason text is on the durable row, in a key.

    The key's value is `LSF.findings`' `why_unread` verbatim, because the reproduce-after
    this item carries is a grep of `promotions.jsonl` for the matcher's own wording
    (`strand check unavailable`) — a key whose value was reworded here would answer a
    different question than the one the ledger is asked. Serialisation is asserted too:
    the ledger is JSON lines, so a value that survives only in a Python dict is still a
    terminal fact.
    """
    row = unread_strand_land["row"]
    assert row["strand_check_unavailable"] == STRAND_UNREAD_WHY, row
    assert "strand check unavailable" in json.dumps(row), row


def test_the_unread_row_and_the_refusal_row_key_the_paths_alike(vault, monkeypatch,
                                                                unread_strand_land):
    """#5046 clause 3: a later pass finds the unread run by its own path, under `paths`.

    "The same key the refusal rows use" is checked, not asserted: this node reads both
    rows out of one ledger — the unread run from the fixture, and a refusal produced here
    by re-patching the matcher to answer a stranded anchor — and compares the key. The
    two rows carry different values under it (this land's paths, not the stranded
    anchors), which is exactly the point: the reader's entry to either run is the path it
    was asked to commit.
    """
    run = unread_strand_land
    assert run["row"]["paths"] == [run["note"]], run["row"]

    monkeypatch.setattr(V.LSF, "findings",
                        lambda _v: (["ledger strand: lloyd/MEMORY.md:3 anchors a row "
                                     "this land leaves live (#3589)"], ""))
    other = _stage(vault, "knowledge/two.md", b"# two\n")
    with pytest.raises(V.VaultRoundError, match="ledger strand"):
        V.land([other], "a land the strand check does refuse")
    refusal = _events("vault_land")[-1]
    assert refusal["strand_refusals"], refusal
    assert refusal["paths"] == [other], refusal
    assert "paths" in run["row"], run["row"]


def test_a_strand_check_that_ran_books_no_unavailable_key(vault, monkeypatch):
    """The key is conditional, or every land becomes suspect: a clean read writes nothing.

    An ordinary `vault_land` row must keep the shape it had before this key existed, so
    the key's PRESENCE is the whole answer to "did that land commit on a blind rung?" —
    which is the same rule `_census_row` and `witness_findings` follow. The matcher is
    patched to the other arm of its own contract, an empty `why_unread` with no
    refusals, which `findings`' docstring calls a real clean read.
    """
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], ""))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note with the strand check looking")
    assert out["ok"] is True, out
    row = _events("vault_land")[-1]
    assert "strand_check_unavailable" not in row, row
    assert "strand_check_unavailable" not in out, out


def test_an_unread_strand_check_still_says_so_on_stderr(unread_strand_land):
    """#5046 clause 4: the stderr witness is kept verbatim beside the new row.

    The line is asserted in full, prefix and tail included, because the behaviour it
    pins is "said out loud, not laundered into a clean zero" — the row is what makes the
    blindness findable a week later, and the print is what makes it impossible for the
    operator in the room to miss. A change that swapped one for the other would satisfy
    every other node here and still lose the witness.
    """
    err = unread_strand_land["err"]
    assert f"vault_round.py: {STRAND_UNREAD_WHY} — landing without it" in err, err
    assert "ledger strand check unavailable" in err, err
    assert "landing without it" in err, \
        "an unread check must never be laundered into a clean zero"


# ── The membership-ROSTER advisory on the landing door (#5070) ───────────────
#
# The census block above counts the board; the doc also hand-types two ROSTERS of which jobs
# exist — §The functions' table and the write-authority tier table — and a live task file a
# roster omits runs unseen. That is the class that reddened #117's land and each of #1102,
# #2630+#2631, #2813 and #2881, and until this round the land route checked nothing about it:
# measured at this round's base, `scripts/automod/vault_round.py` held zero references to
# `validate_tasks`, `doc_membership_warnings`, `DOC_MEMBERSHIP`, `table_drift` or `jm.TABLES`.
# These nodes pin that the route which actually puts a file on the board now reads both
# rosters through the SAME call the nightly makes (`jobs_membership.table_drift`), and that it
# reports rather than refuses.
#
# Report-only by ruling (#4962's owed-check, 2026-12-10): the doc lives in THIS repo while the
# commit goes to the vault, so the lander cannot fix a roster in the same change even to be rid
# of a refusal. Most of what follows is therefore assertions that nothing happened — the commit
# stands, no path is refused, nothing is reverted, and `validate()`'s error list is the list it
# returns when the rosters agree.

ROSTER_ROW = "| job-{i} | #{i} | a job |\n"


def _roster_doc(tmp_path, monkeypatch, *, functions, tiers, extra_rows=(),
                headers=True) -> Path:
    """Point `jobs_membership.JOBS_DOC` at a doc whose two rosters name exactly these ids.

    Both header lines are written because `jobs_membership.table_rows` locates a table by its
    header and raises `UnreadableDoc` for a text holding neither — which is the shape the
    unreadable case below needs, so `headers=False` uppercases both. `extra_rows` ride inside
    the functions table, immediately after its rows, so a node can put a row of any shape (a
    `Retired` one) where the roster reader will see it.

    Pointed rather than read for real because the doc under test is in this checkout while the
    board is a scratch vault: a live pair of rosters here would be two lists a doc edit would
    silently invalidate, which is the mistake this whole class is about.
    """
    from scripts.autonomy import jobs_membership as jm
    doc = tmp_path / "autonomy-jobs.md"
    fh = jm.FUNCTIONS_HEADER if headers else jm.FUNCTIONS_HEADER.upper()
    th = jm.TIERS_HEADER if headers else jm.TIERS_HEADER.upper()
    doc.write_text(
        "## The functions\n\n" + fh + "\n|---|---|---|\n"
        + "".join(ROSTER_ROW.format(i=i) for i in functions)
        + "".join(extra_rows)
        + "\n## Tiers\n\n" + th + "\n|---|---|---|\n"
        + "".join(ROSTER_ROW.format(i=i) for i in tiers)
        + "\n## Measure\n\nProse about the fleet.\n", encoding="utf-8")
    monkeypatch.setattr(jm, "JOBS_DOC", doc)
    return doc


def _seed_task(vault, name, *, id_):
    """Commit a task file onto the board, so it is part of the base and not this land."""
    (vault / "autonomy" / name).write_text(
        f"---\nid: {id_}\nstatus: draft\n---\n\n{CONTRACT}\n\n# old job\n", encoding="utf-8")
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", f"seed {name}")


def _new_task(vault, name, *, id_):
    """Put a NEW task file in the working tree, uncommitted, for a land to take."""
    (vault / "autonomy" / name).write_text(
        f"---\nid: {id_}\nstatus: draft\n---\n\n{CONTRACT}\n\n# new job\n", encoding="utf-8")


def test_a_land_whose_roster_omits_the_new_id_names_that_table_and_still_lands(
        vault, tmp_path, monkeypatch):
    """Clauses 1 and 2: one line naming the doc, the ONE table that omits the id, and the id.

    The board holds `1-task.md` at the base; this land creates `2-new.md`. The doc names #1 in
    both rosters and #2 in the functions table only, so the tier table is the sole drift — and
    naming exactly one table is the point. An advisory that said only "the tables are stale"
    would send the reader off to re-derive which one, which is the thing the line exists to
    spare them.
    """
    _roster_doc(tmp_path, monkeypatch, functions=(1, 2), tiers=(1,))
    _new_task(vault, "2-new.md", id_=2)

    out = V.land(["autonomy/2-new.md"], "task(#0): roster a new job")

    assert out["ok"] is True, f"a roster advisory refused the land: {out}"
    assert out["commit"], out
    assert "rejected" not in out, out
    assert (vault / "autonomy" / "2-new.md").exists(), "the land reverted the file"
    advisory = out.get("table_membership_advisory")
    assert advisory, f"no advisory though the tier table omits #2: {out}"
    lines = advisory.strip().splitlines()
    assert len(lines) == 1, f"one drifting roster should produce one line:\n{advisory}"
    assert "DOC_TABLE_MEMBERSHIP" in advisory, advisory
    assert "autonomy-jobs.md" in advisory, advisory
    assert "the write-authority tier table" in advisory, advisory
    assert "functions table" not in advisory, advisory
    assert "#2" in advisory and "add #2's row" in advisory, advisory
    row = _events("vault_land")[-1]
    assert row["ok"] is True, row
    assert row.get("table_membership_advisory") == advisory, (
        f"the row and the outcome disagree:\n{row}\n{out}")


def test_a_row_that_retires_the_id_is_never_reported_as_an_omission(vault, tmp_path,
                                                                   monkeypatch):
    """Clause 2's second half, and its control: one word in the doc decides the report.

    `9-old.md` is on the board while the doc's own functions-table row says `Retired`, which is
    how `jobs_membership.retired_named_ids` reads a discharged id (`#36`'s row is the live
    example) — a board that has not finished moving the file to `_archived/` is the ordinary
    state, not drift. The doc discharges #36's shape by the ROW, not by an allowlist, so the
    mutation below changes only the word `Retired` and the same board must then name #9 in both
    rosters. That is what keeps the first assertion from being satisfied by an advisory that
    never ran. The rosters also name #3 with no file behind it, and the report must not call
    that a missing id: a ghost is the doc's stale row, not this land's omission.
    """
    _seed_task(vault, "9-old.md", id_=9)
    doc = _roster_doc(tmp_path, monkeypatch, functions=(1, 2, 3), tiers=(1, 2, 3),
                      extra_rows=["| #9 | — | Retired 2026-11-01, file in _archived/ |\n"])
    _new_task(vault, "2-new.md", id_=2)

    out = V.land(["autonomy/2-new.md"], "task(#0): roster a new job")

    assert out["ok"] is True, out
    assert "table_membership_advisory" not in out, (
        f"a row that retires #9 did not discharge it:\n{out}")

    text = doc.read_text(encoding="utf-8")
    mutated = text.replace("Retired 2026-11-01", "moved 2026-11-01")
    assert mutated != text, "the mutation landed on nothing, so the silence above proves nothing"
    doc.write_text(mutated, encoding="utf-8")
    _new_task(vault, "3-new.md", id_=3)

    out2 = V.land(["autonomy/3-new.md"], "task(#0): roster a second job")

    assert out2["ok"] is True, out2
    advisory = out2.get("table_membership_advisory", "")
    report = [ln for ln in advisory.splitlines() if "#9" in ln]
    assert len(report) == 2, (
        f"without the word Retired both rosters omit #9, so each should be named once:\n"
        f"{advisory}")
    assert any("functions table" in ln for ln in report), advisory
    assert any("write-authority tier table" in ln for ln in report), advisory
    assert "#3" not in advisory, (
        f"#3 is a ghost (named, no file) and this land created it and listed it — it is not an "
        f"omission:\n{advisory}")


def test_nothing_table_shaped_when_nothing_was_created_or_the_doc_cannot_be_read(
        vault, tmp_path, monkeypatch):
    """Clause 3: five silences and one control, and `validate()`'s errors are doc-independent.

    The rosters start empty — every live id unlisted, the maximally drifting doc — so each
    silence below is a consequence of the rule rather than of a quiet fixture, and the CREATE
    in the middle that DOES speak is the control that the door is alive on this tree.
    """
    doc = _roster_doc(tmp_path, monkeypatch, functions=(), tiers=())

    # A skill edit creates no board member.
    (vault / "skills" / "foo" / "SKILL.md").write_text(
        "---\nname: foo\n---\n# foo\n\nchanged\n", encoding="utf-8")
    out = V.land(["skills/foo/SKILL.md"], "skills: touch a runbook")
    assert out["ok"] is True and "table_membership_advisory" not in out, out

    # An EDIT to a file whose name is `autonomy/<digits>-*.md`, under a doc that does not name
    # that id at all: a rule keyed on the pathname would report #1 here, and be wrong.
    (vault / "autonomy" / "1-task.md").write_text(
        SEED_TASK_TEXT + "\nA step the round added.\n", encoding="utf-8")
    out2 = V.land(["autonomy/1-task.md"], "task(#1): edit an existing job")
    assert out2["ok"] is True and "table_membership_advisory" not in out2, (
        f"an edit named #1 as unlisted — the rule keyed on the name, not on a new file: {out2}")

    # The control: a CREATE under the same empty rosters must speak.
    _new_task(vault, "2-new.md", id_=2)
    out3 = V.land(["autonomy/2-new.md"], "task(#0): roster a new job")
    assert out3["ok"] is True, out3
    assert "table_membership_advisory" in out3, (
        f"a create under a doc naming no id stayed silent, so the silences above are a dead "
        f"door and not a rule: {out3}")

    # A doc whose headings were reworded holds no roster to read: silence, never agreement.
    _roster_doc(tmp_path, monkeypatch, functions=(), tiers=(), headers=False)
    _new_task(vault, "3-new.md", id_=3)
    out4 = V.land(["autonomy/3-new.md"], "task(#0): roster a third job")
    assert out4["ok"] is True and "table_membership_advisory" not in out4, out4
    # Silence, not a substitute claim: an unread doc must not buy its way into the outcome with
    # an "in sync" key. The guard block's own prose is not this door's report.
    assert not [k for k in out4 if "membership" in k or "roster" in k], out4
    assert "DOC_TABLE_MEMBERSHIP" not in json.dumps(out4), (
        f"an unread doc emitted a roster line: {out4}")

    # A doc that is not on disk at all is the same answer.
    from scripts.autonomy import jobs_membership as jm
    monkeypatch.setattr(jm, "JOBS_DOC", tmp_path / "nope" / "autonomy-jobs.md")
    _new_task(vault, "4-new.md", id_=4)
    out5 = V.land(["autonomy/4-new.md"], "task(#0): roster a fourth job")
    assert out5["ok"] is True and "table_membership_advisory" not in out5, out5

    # Agreement: both rosters name every live id. The board holds #1 (seeded) and #2, #3 and #4
    # (created by the three lands above — an unreadable doc silences the report, it does not
    # stop the commit), and this land adds #5, so a doc naming 1..5 is in sync both ways.
    _roster_doc(tmp_path, monkeypatch, functions=(1, 2, 3, 4, 5), tiers=(1, 2, 3, 4, 5))
    _new_task(vault, "5-new.md", id_=5)
    out6 = V.land(["autonomy/5-new.md"], "task(#0): roster a fifth job")
    assert out6["ok"] is True and "table_membership_advisory" not in out6, out6

    # And the report-only bound: `validate()` answers the same whatever the doc says, because
    # nothing table-shaped ever reaches the refusal chain.
    agreeing = V.validate(["autonomy/1-task.md"])[0]
    doc.write_text("prose with no tables at all\n", encoding="utf-8")
    drifting = V.validate(["autonomy/1-task.md"])[0]
    assert agreeing == drifting, (
        f"the rosters reached validate(): {agreeing!r} vs {drifting!r}")


# ── #5082: the census and orphan rungs book their unread the way #5046 booked strand ──
#
# The two rungs with no unread test at all before this. `LSF.census_report` answers the
# pair `(text, why_unread)` and is the unrowed-add LEDGER census, not the doc-membership
# count `_census_row` writes as `census_advisory`; `OTF.findings` answers the triple
# `(records, lines, why_unread)`. Each node patches the other three matchers to a clean
# read, so the key that appears is this rung's alone and a key that merges the rungs
# cannot pass the node that follows.
#
# No WHY below asserts a reason that is live today: like #5046's block, this is an
# observability change, and the value pinned is only the shape a real matcher returns.


def test_an_unread_census_check_lands_anyway_and_books_its_reason(vault, capsys,
                                                                  monkeypatch):
    """#5082 clauses 1 and 4, census rung: blind, committed, and recorded twice over.

    The rung stays fail-open by ruling — no census list has ever refused a land, and the
    REQUIRE-a-row question stays the open #3543/#3539 ruling the census exists to
    illuminate. What changes is persistence: the sentence used to reach only `logs/mcp.err`,
    which is rotated at 10 MB and which `logtail.py` does not surface, because this line
    parses to neither ERROR nor CRITICAL. The key's value is `LSF.census_report`'s own
    second slot, and the stderr line is asserted in full because the row is added BESIDE
    the witness, never in place of it.
    """
    monkeypatch.setattr(V.LSF, "census_report", lambda _v: ("", CENSUS_UNREAD_WHY))
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], ""))
    monkeypatch.setattr(V.OTF, "findings", lambda _v: ([], [], ""))
    monkeypatch.setattr(V.STF, "findings", lambda _v: ([], [], ""))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note while the census check cannot run")

    assert out["ok"] is True, out["errors"]
    assert note in _head_paths(vault), _head_paths(vault)
    err = capsys.readouterr().err
    assert f"vault_round.py: {CENSUS_UNREAD_WHY}" in err, err
    assert "unrowed-add census unavailable" in err, err
    row = _events("vault_land")[-1]
    assert row["ok"] is True, row
    assert row["census_check_unavailable"] == CENSUS_UNREAD_WHY, row
    assert out["census_check_unavailable"] == CENSUS_UNREAD_WHY, out
    assert "census_advisory" not in row, (
        "the ledger census and the doc-membership census are different checks and must "
        "not share a key: " + json.dumps(row))


def test_an_unread_orphan_check_lands_anyway_and_books_its_reason(vault, capsys,
                                                                  monkeypatch):
    """#5082 clauses 1 and 4, orphan rung: `OTF.findings`' unread slot reaches the row.

    This rung refuses when it CAN look (an unhooked topic file is un-staged and the land
    raises), so the unread arm is the only state in which it commits while saying it did
    not check — and until now that state left no trace a later pass could read. The full
    line is asserted with its ` — landing without it` tail, which is what tells a reader
    of the terminal that the commit is not a clean scan.
    """
    monkeypatch.setattr(V.OTF, "findings", lambda _v: ([], [], ORPHAN_UNREAD_WHY))
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], ""))
    monkeypatch.setattr(V.LSF, "census_report", lambda _v: ("", ""))
    monkeypatch.setattr(V.STF, "findings", lambda _v: ([], [], ""))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note while the orphan check cannot run")

    assert out["ok"] is True, out["errors"]
    assert note in _head_paths(vault), _head_paths(vault)
    err = capsys.readouterr().err
    assert f"vault_round.py: {ORPHAN_UNREAD_WHY} — landing without it" in err, err
    assert "orphan topic-file check unavailable" in err, err
    row = _events("vault_land")[-1]
    assert row["ok"] is True, row
    assert row["orphan_check_unavailable"] == ORPHAN_UNREAD_WHY, row
    assert out["orphan_check_unavailable"] == ORPHAN_UNREAD_WHY, out


def test_three_blind_sibling_rungs_book_three_different_keys(vault, capsys, monkeypatch):
    """#5082 clause 2: one land, three blind rungs, three keys, three different values.

    Three keys and not one, by the scope ruling #5046 left open and #5082 settles: a
    shared key would answer "was SOME check blind?" when the question a ledger pass has to
    ask is WHICH one, and reusing `strand_check_unavailable` would make the day-old
    strand count unreadable. The strand matcher is patched unread here too, on purpose:
    "not equal to `strand_check_unavailable`'s value" has to be a comparison the row can
    actually make, not a key that happens to be absent. `census_advisory` is checked the
    same way, and no `*_refusals` key may appear, because an unread check is not a refusal
    — booking it under a refusal key would make both counts unreadable at once.
    """
    monkeypatch.setattr(V.LSF, "census_report", lambda _v: ("", CENSUS_UNREAD_WHY))
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], STRAND_UNREAD_WHY))
    monkeypatch.setattr(V.OTF, "findings", lambda _v: ([], [], ORPHAN_UNREAD_WHY))
    monkeypatch.setattr(V.STF, "findings", lambda _v: ([], [], CLOCK_UNREAD_WHY))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note with every sibling check blind")

    assert out["ok"] is True, out["errors"]
    assert note in _head_paths(vault), _head_paths(vault)
    row = _events("vault_land")[-1]
    values = {"census_check_unavailable": CENSUS_UNREAD_WHY,
              "orphan_check_unavailable": ORPHAN_UNREAD_WHY,
              "clock_check_unavailable": CLOCK_UNREAD_WHY}
    for key, why in values.items():
        assert row[key] == why, (key, row)
        assert out[key] == why, (key, out)
    assert len(set(values.values())) == 3, values
    assert row["strand_check_unavailable"] == STRAND_UNREAD_WHY, row
    assert set(values.values()).isdisjoint({STRAND_UNREAD_WHY}), row
    assert row.get("census_advisory") not in set(values.values()), row
    assert not [k for k in row if k.endswith("_refusals")], (
        "an unread rung is not a refusal: " + json.dumps(row))
    # Three sentences, three prints: the keys do not replace any of them.
    err = capsys.readouterr().err
    for witness in (f"vault_round.py: {CENSUS_UNREAD_WHY}",
                    f"vault_round.py: {ORPHAN_UNREAD_WHY} — landing without it",
                    f"vault_round.py: {CLOCK_UNREAD_WHY} — landing without it",
                    f"vault_round.py: {STRAND_UNREAD_WHY} — landing without it"):
        assert witness in err, (witness, err)


def test_three_clean_sibling_reads_book_none_of_the_three_keys(vault, monkeypatch):
    """#5082 clause 3: an ordinary land keeps the row shape it had before these keys.

    All four matchers answer their clean arm — empty `why_unread`, no refusals — and none
    of the three keys may appear on the row or on the returned outcome. Without this the
    key's presence stops being the whole answer to "did that land commit on a blind rung?"
    and every row in `promotions.jsonl` becomes suspect, which is the same rule
    `_census_row`, `_strand_unread_row` and `_table_membership_row` keep.
    """
    monkeypatch.setattr(V.LSF, "census_report", lambda _v: ("", ""))
    monkeypatch.setattr(V.LSF, "findings", lambda _v: ([], ""))
    monkeypatch.setattr(V.OTF, "findings", lambda _v: ([], [], ""))
    monkeypatch.setattr(V.STF, "findings", lambda _v: ([], [], ""))
    note = _stage(vault, "knowledge/note.md", b"# note\n")
    out = V.land([note], "land a note with every check looking")

    assert out["ok"] is True, out
    row = _events("vault_land")[-1]
    keys = ("census_check_unavailable", "orphan_check_unavailable",
            "clock_check_unavailable", "strand_check_unavailable")
    for key in keys:
        assert key not in row, (key, row)
        assert key not in out, (key, out)


# ── #5121: a probe that ran has to be able to say so ──────────────────────────
#
# 24 probe-bearing `vault_land` rows after 2026-12-08T18:09:58Z read `state: skipped`
# and not one read `checked`; 18 of the last 20 carried `proposed_runs: 0`, and
# between them they held the gate's tests lock for 33,158.8 s inside `land()`. None
# of that was a scope problem. The derivation asks parallel + 4 re-ask draws, so an
# expensive land asks far more than the ceiling, `share(2)` then hands each serial
# draw some 55 s, and both children come back `ran: 0` — the probe was out-asking its
# own budget, and the row could not distinguish that from never having run. Three
# changes, one node each below: the witness draw follows the losers instead of the
# whole parallel failure set, a draw that DID complete is recorded as `checked`, and
# the ceiling sits where the worst measured land actually fits.


def test_the_witness_file_draw_follows_the_losers_of_the_node_draw_not_the_run(tmp_path,
                                                                              monkeypatch,
                                                                              vault,
                                                                              guard_tree,
                                                                              probed):
    """The second proposed draw covers the files of the nodes STILL losing, not the files
    of every node the parallel run named (#5121 clause 1).

    The live shape, measured on the newest row: a candidate draw fails 74 nodes spread over
    dozens of files, the node-scoped re-ask re-clears all but a residue, and the file-scoped
    witness draw then re-ran EVERY file the parallel run had named — the files whose nodes
    the node draw had just cleared included, for 135 s and more, and on the rows that timed
    out for nothing at all. #5009 left that draw wide deliberately and its comment said the
    witness "is not narrowed at all"; #5121 rewrote that rule, because what is being
    economised is not #2283's comparison — the losing node still gets its WHOLE file
    re-run, which is exactly the witness that separates a flake from a disagreement — it is
    the files with no live claim left on this land.

    Eight failing nodes over eight distinct files, one of which re-loses the node draw: the
    witness draw has to be handed one file and the row has to report one target and one file
    for it. The witness rule itself is untouched, and stays where #2283 put it: a node that
    loses one draw and wins the file-scoped draw is a flake and is never refused, which
    `test_a_node_that_wins_the_file_scoped_witness_draw_is_a_flake_not_a_refusal` above
    pins, and which is why narrowing had to stop at the files rather than at the nodes.
    """
    _disagreement_vault(vault)
    loser = "tests/test_a.py::test_one"
    many = [f"tests/test_{c}.py::test_one" for c in "abcdefgh"]
    assert len({n.split("::")[0] for n in many}) == 8, many
    re_asked = _budget_runs(
        monkeypatch,
        parallel={"seconds": 10.0, "failed": many},
        re_ask=[{"seconds": 10.0, "failed": [loser]}, {"seconds": 10.0, "failed": [loser]}],
        base=[{"seconds": 1.0, "failed": [loser]}, {"seconds": 1.0, "failed": [loser]}],
        queue_wait_s=0.0)
    probed(guard_tree, vault)
    out = V.land(["skills/foo/SKILL.md"], "#5121 the witness follows the losers",
                 item_id=None)
    assert out["ok"], out
    assert re_asked == [many, ["tests/test_a.py"]], (
        f"the node draw was handed the eight failing nodes and the witness draw the ONE "
        f"file of the node that re-lost it; the wide form re-ran all eight files: "
        f"{re_asked}")
    assert out["guards"]["retry_scope"] == "node", out["guards"]
    blocks = [v for v in out["guards"].values() if isinstance(v, dict) and "targets" in v]
    assert len(blocks) >= 2, out["guards"]
    assert blocks[0]["targets"] == 8, blocks[0]
    assert blocks[-1]["targets"] == 1 and blocks[-1]["files"] == 1, (
        f"a node the node draw cleared has no claim on this land, so the witness draw pays "
        f"for one file and says so on the row: {blocks[-1]}")


def test_the_draw_that_did_complete_is_recorded_as_checked_and_not_as_a_skip(tmp_path,
                                                                            monkeypatch,
                                                                            vault,
                                                                            guard_tree,
                                                                            probed):
    """A candidate run plus a node draw that completed is `checked`, even when the second
    draw could not run at all (#5121 clause 2).

    Every one of the 24 probe-bearing lands since the cutoff carried `state: skipped`,
    though each had a candidate run and a re-ask that came back with node names in it:
    `skipped` on this ledger means the probe abstained, and the half-completed shape
    returned the same word as the two shapes above it where genuinely nothing ran. Days of
    the ledger therefore read as though the probe had never been consulted.

    This is not a verdict and it does not refuse. The node is still unadjudicated, it goes
    out under `unadjudicated`/`unadjudicated_count` exactly as before, and the comparison
    that would refuse is still not reached — so the entry-1 fail-closed ruling, which wants
    a completed candidate run with `unadjudicated_count > 0`, has a row to be written on.
    What changed is only that the ledger records that a re-ask ran and what it saw. The
    returns above this one, where nothing completed or nothing could start, stay `skipped`:
    `test_a_budget_that_cannot_hold_a_run_reports_it_before_starting_one` pins the
    nothing-could-start return and `test_a_probe_that_cannot_judge_proceeds_and_says_why_on_the_row`
    the nothing-ran one, both green beside this node. The two nodes whose SECOND proposed draw
    reports nothing (`test_the_first_serial_re_ask_is_bounded_so_the_second_proposed_draw_still_launches`,
    `test_the_named_failures_span_every_draw_and_are_capped_beside_the_true_count`) moved with
    this change from asserting `skipped` to asserting `checked`, which is what makes the two
    states distinguishable on a row at all.
    """
    _disagreement_vault(vault)
    # One proposed draw reports SEEN_A losing, the other launches and reports nothing: the
    # half-completed shape the live ledger was full of. The draw that did not report is the
    # harness's own canned `ran: 0` shape, not a hand-written verdict.
    _budget_runs(
        monkeypatch,
        parallel={"seconds": 100.0, "failed": [SEEN_A]},
        re_ask=[{"seconds": 70.0, "failed": [SEEN_A]},
                {"seconds": 45.0, "ran": 0, "failed": [],
                 "note": "canned: timed out after 45.0s"}],
        base=[{"seconds": 1.0, "failed": [SEEN_A]}, {"seconds": 1.0, "failed": [SEEN_A]}],
        queue_wait_s=0.0)
    probed(guard_tree, vault,
           budget_ledger=_budget_ledger(tmp_path, [_drawn_row(100.0, 20.0)],
                                        name="tight-budget.jsonl"))
    out = V.land(["skills/foo/SKILL.md"], "#5121 a completed draw is not a skip",
                 item_id=None)
    assert out["ok"], out
    rep = out["guards"]
    assert "only 1 of the 2 draws" in rep["reason"], rep
    assert rep["proposed_runs"] == 1, rep
    assert rep["state"] == "checked", rep
    assert rep.get("refuse") is not True, rep
    assert rep["unadjudicated"] == [SEEN_A] and rep["unadjudicated_count"] == 1, rep
    assert "heavy_rung_verdict" in rep, rep
    row = _events("vault_land")[0]
    assert row["guards"]["state"] == "checked", row
    assert row["guards"]["unadjudicated_count"] == 1, row


def test_the_probe_ceiling_is_where_the_measured_worst_land_fits(tmp_path):
    """1,200.0 s: above the heaviest land the ledger has ever measured, below the rung that
    has to wait for it (#5121 clause 4).

    The bound is arithmetic, not taste. The heaviest post-#5009 candidate draw in the
    promotions ledger is 895.7 s, the node-scoped re-ask that completed on 2026-12-08 took
    111 s, and the file draw that followed it could not finish inside the >135 s it needed:
    1,141.7 s of measured need. The 900.0 s ceiling therefore could not fit one completed
    probe of this shape however narrow the draws were narrowed, which is why clause 1's
    narrowing on its own could not have produced a verdict. The other bound is
    `Gate.SERIAL_MAX_WAIT` (2,400.0 s) — the probe holds the tests lock from winning the
    slot to its `finally`, so a bigger ceiling is an open-ended hold on every gate on the
    box, sized by whatever the last slow run cost. 1,200.0 s sits between the two with
    58.3 s of slack on the measured need.

    The truncation rule itself is pinned in `tests/test_automod_hardening.py`, where a
    derivation that lands exactly on the ceiling is granted the ceiling unmarked.
    """
    from scripts.automod import gate as GA
    from scripts.automod import vault_guards as VG

    worst_candidate_s, node_draw_s, file_draw_s = 895.7, 111.0, 135.0
    assert VG.PROBE_BUDGET_CEILING_S == 1200.0, VG.PROBE_BUDGET_CEILING_S
    assert worst_candidate_s + node_draw_s + file_draw_s <= VG.PROBE_BUDGET_CEILING_S, (
        f"{worst_candidate_s} + {node_draw_s} + {file_draw_s} = "
        f"{worst_candidate_s + node_draw_s + file_draw_s:.1f} s of measured need has to fit "
        "inside the ceiling or an expensive land cannot reach a verdict")
    assert VG.PROBE_BUDGET_CEILING_S <= GA.Gate.SERIAL_MAX_WAIT, (
        "the probe holds the tests lock across its whole budget and a queued gate waits "
        f"{GA.Gate.SERIAL_MAX_WAIT} s for it, so the ceiling is bounded by the rung")
    src = (repo() / "scripts" / "automod" / "vault_guards.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    at = next(i for i, l in enumerate(lines) if l.startswith("PROBE_BUDGET_CEILING_S ="))
    comment = "\n".join(lines[max(0, at - 12):at])
    assert "900" in comment and "292.6" in comment and "2400" in comment, (
        "#5067's rule for this constant: the comment names the input that would put the "
        "old figure back. 900.0 s was three of the slowest parallel draws ever rowed "
        "(292.6 s, 2026-10-06T17:57:25Z) and 2400.0 s is the rung's own ceiling — a reader "
        "who finds cheaper lands has to be able to see both bounds and where the old number "
        f"came from: {comment!r}")


# ── #5123: the two documented CLI subcommands, driven as real processes ───────────────
#
# `scripts/automod/vault_round.py` advertises `python -m scripts.automod.vault_round
# {validate,land}`, and until #5123 its `if __name__ == "__main__"` dispatch sat at :3340
# ABOVE four helpers both routes call. A child process ran the dispatch while the module
# body was still executing, so those names were not bound yet: `land` committed the vault
# and then died building its own `vault_land` row literal, and `validate` died with
# `NameError: name '_first_arm_errors' is not defined` on an autonomy first arm. No node in
# this file could see either half — the existing CLI land node monkeypatched `V.land`, so
# `_land` and its splats never ran, and the one green subprocess node staged a `skills/`
# file, which `schedule_state_errors` skips before it reaches the helper. These three nodes
# spawn the module as a child of the checkout under test, so the only thing they can observe
# is where the dispatch sits: red on the mid-file ordering, green at the foot.


def _cli_task_text(task_id: int, status: str) -> str:
    """An `autonomy/<id>-*.md` whose body carries the loader's own contract line.

    The contract line is imported, never copied: a task file without it is refused by the
    body rail for a reason that has nothing to do with the dispatch, and a copy here would
    silently rot the day the contract text moves.
    """
    from agent_mcp._shared import TASK_BODY_CONTRACT as _CONTRACT
    return (f"---\nid: {task_id}\nstatus: {status}\n---\n\n"
            f"{_CONTRACT}\n\n# the task\n")


def _cli_run(vault, tmp_path, *argv: str) -> tuple[subprocess.CompletedProcess, list[dict]]:
    """Run `python -m scripts.automod.vault_round <argv>` as a real child of THIS checkout.

    Three redirects, each one needed for the child to touch nothing real: the vault comes
    from `LLOYD_VAULT_ROOT` (the scratch fixture), the promotion ledger from
    `LLOYD_AUTOMOD_STATE` (an empty directory under `tmp_path`, so the `vault_land` rows
    this node reads back are this land's and nobody else's), and the module from
    `PYTHONPATH`+`cwd` (the checkout under test, which in a gate is the round's snapshot —
    the child must import the bytes the node is grading).

    The child inherits `LLOYD_VAULT_GUARD_PROBE=1` from `tests/conftest.py`, which is what
    keeps this a seconds-long test: the nesting rule skips the ~300 s code-agreement probe
    that `land()` otherwise runs, and which the CLI route still runs in production.
    """
    state = tmp_path / "cli-automod-state"
    state.mkdir(parents=True, exist_ok=True)
    env = {**os.environ,
           "LLOYD_VAULT_ROOT": str(vault),
           "LLOYD_AUTOMOD_STATE": str(state),
           "PYTHONPATH": str(repo())}
    proc = subprocess.run([sys.executable, "-m", "scripts.automod.vault_round", *argv],
                          cwd=str(repo()), env=env, capture_output=True, text=True)
    ledger = state / "promotions.jsonl"
    rows = ([r for r in S.read_events(path=ledger) if r.get("event") == "vault_land"]
            if ledger.exists() else [])
    return proc, rows


def _cli_failure_witness(proc: subprocess.CompletedProcess) -> str:
    """What a red on these nodes prints: the child's exit code and both of its streams."""
    return (f"exit {proc.returncode}\n--- stdout ---\n{proc.stdout[-3000:]}\n"
            f"--- stderr ---\n{proc.stderr[-3000:]}")


def test_the_cli_land_subprocess_exits_zero_with_its_json_outcome(vault, tmp_path):
    """#5123 clause 1. The `land` invocation the docstring advertises lands, as a process.

    Asserted on the three observables a caller has — exit code, stdout, stderr — because the
    bug was one of them going missing rather than being wrong: pre-fix the vault commit was
    already made when `_land` raised `NameError: name '_census_row' is not defined` at the
    row literal, so the child exited 1, printed no JSON, and left a traceback on stderr. The
    commit assertion is here too because that is the half that made the crash destructive:
    bytes were in `~/obsidian` history that the caller was told had not happened.
    """
    rel = "backlog/9-item.md"
    (vault / rel).write_text("---\nstatus: done\n---\n# item\n\nLanded through the CLI.\n",
                             encoding="utf-8")
    proc, _rows = _cli_run(vault, tmp_path, "land", "-m", "#5123 the CLI land lands", rel)
    assert "Traceback" not in proc.stderr and "NameError" not in proc.stderr, \
        _cli_failure_witness(proc)
    assert proc.returncode == 0, _cli_failure_witness(proc)
    out = json.loads(proc.stdout)
    assert out["ok"] is True, out
    head = git(vault, "rev-parse", "HEAD").stdout.strip()
    assert head.startswith(str(out["commit"])), \
        f"the commit the CLI reported ({out['commit']}) is not the vault HEAD ({head})"
    assert "status: done" in git(vault, "show", f"HEAD:{rel}").stdout


def test_the_cli_land_subprocess_books_a_vault_land_row_for_the_commit_it_made(
        vault, tmp_path):
    """#5123 clause 2. A successful CLI land leaves its durable row, not just its commit.

    The row is the whole point of the land: it is what `scripts/maintenance/*` and the owed
    passes read back, and the scan #5123 owes after landing is over exactly the commits this
    crash made without one. Read from the child's own redirected ledger, so the sha in the
    row is the one this command printed — not a row some earlier test wrote into the shared
    state directory.
    """
    rel = "backlog/9-item.md"
    (vault / rel).write_text("---\nstatus: done\n---\n# item\n\nLanded through the CLI.\n",
                             encoding="utf-8")
    proc, rows = _cli_run(vault, tmp_path, "land", "-m", "#5123 the CLI land books its row", rel)
    assert proc.returncode == 0, _cli_failure_witness(proc)
    out = json.loads(proc.stdout)
    assert len(rows) == 1, f"{len(rows)} vault_land rows for one CLI land: {rows}"
    row = rows[0]
    assert row["ok"] is True, row
    assert str(row["commit"]) == str(out["commit"]), \
        f"the row books {row.get('commit')!r} but the CLI printed {out['commit']!r}"
    assert row["paths"] == [rel], row


def test_the_cli_validate_subprocess_answers_a_first_arm_in_json_not_a_traceback(
        vault, tmp_path):
    """#5123 clause 3. `validate` as a real process answers with a payload, in both directions.

    The first arm is the shape that used to crash: `schedule_state_errors` asks
    `first_arm_allowed`, and when policy allows the move it extends its errors with
    `_first_arm_errors` — a helper that sat under the dispatch, so the child died there.
    What the shipped rule ANSWERS on that path is measured, not assumed: a session-less CLI
    process resolves to "not a round" (`round_worktree_for_session(None)` is None), so
    `_first_arm_errors` returns no error and the arm is allowed. The clause's `exits 1 with
    a {false, ...} payload` is therefore true of this route one shape over, and this node
    pins that too, from the same rail in the same process: a task CREATED `status: up_next`
    is refused, as JSON. Read the two halves for what each one witnesses: only the move
    reaches the crashed line, because a create is answered by `schedule_state_errors`'s
    create branch, which `continue`s before it — so the refusal half is non-vacuity for
    "the rail runs in a child and can say no there", and the draft->up_next half is the
    ordering witness. Claiming the split is what keeps the node honest about which assert
    would have caught #5123.
    """
    rel = "autonomy/1-task.md"
    # The fixture's vault HEAD holds the task at `status: up_next`; commit it back to
    # `draft` first, or the working-tree edit is no move at all and the rail is skipped.
    (vault / rel).write_text(_cli_task_text(1, "draft"), encoding="utf-8")
    git(vault, "add", rel)
    git(vault, "commit", "-q", "-m", "the task goes back to draft")
    (vault / rel).write_text(_cli_task_text(1, "up_next"), encoding="utf-8")

    proc, _rows = _cli_run(vault, tmp_path, "validate", rel)
    assert "Traceback" not in proc.stderr and "NameError" not in proc.stderr, \
        _cli_failure_witness(proc)
    assert proc.returncode == 0, _cli_failure_witness(proc)
    allowed = json.loads(proc.stdout)
    assert allowed["errors"] == [], allowed
    assert rel in allowed["buckets"]["validated"], allowed

    probe = "autonomy/9999-probe.md"
    (vault / probe).write_text(_cli_task_text(9999, "up_next"), encoding="utf-8")
    bad, _bad_rows = _cli_run(vault, tmp_path, "validate", probe)
    assert bad.returncode == 1, _cli_failure_witness(bad)
    refused = json.loads(bad.stdout)
    assert refused["ok"] is False, refused
    assert any(probe in e and "arms a task" in e for e in refused["errors"]), refused


# --------------------------------------------------------------------------- #
# #5138: the vault-agreement probe's DRAW may not export a vault name that
# outranks the suite's own way of moving the vault.
#
# The process boundary this pins is the one the probe crosses twice a land: the
# probe's own process launches a fresh pytest (the "draw") over every
# vault-reading guard file, and the draw in turn launches guard children. Three
# things have to be true at once across that boundary, and no single-node test of
# `vault_root()` can see any of them:
#
#   * a node whose fixture redirects the vault by patching `pathlib.Path.home`
#     has to pass inside the draw — that is the #5138 family, 34 nodes of 1,075
#     red inside `_run_selection`'s environment and 1 outside it at `2b2dd8c0e`;
#   * the probe's own witnesses, which resolve their corpus through
#     `LLOYD_VAULT_ROOT`, have to keep resolving it to the draw's mirror, by
#     subscript and without a KeyError;
#   * `architecture/autonomy.md`'s citation has to keep landing on the line that
#     hands the child its vault.
#
# The mechanism is `_draw_knob`: the name is exported only where it changes the
# answer — where `vault` is not already the directory `<home>/obsidian` — and is
# handed EMPTY where the two routes already agree, because an empty value is what
# `app/data_root.py` reads as no override at all and so hands a test back the
# `Path.home()` mechanism it was written against.
# --------------------------------------------------------------------------- #

#: One node, run by the probe itself, that reads the vault down both routes and
#: refuses the draw from inside the child. Every value it checks is one the draw's
#: own process sees, so this is the answer `tests/test_automod_vault_round.py`
#: cannot get by looking at the parent's dictionary.


_REPO = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------- #
# #5138: the vault-agreement probe's DRAW may not hand its child a vault name that
# outranks the suite's own way of moving the vault.
#
# The process boundary this section pins is the one the probe crosses twice a land:
# the probe's own process launches a fresh pytest (the "draw") over every
# vault-reading guard file, and that draw launches guard children of its own. Three
# things have to hold across it at once, and no single-node test of `vault_root()`
# can see any of them:
#
#   * a node whose fixture redirects the vault by patching `pathlib.Path.home` has
#     to pass inside the draw. That is the #5138 family: 34 nodes of the six files
#     the item names were red inside `_run_selection`'s environment and 1 outside it
#     at `2b2dd8c0e`, and 74 across the whole selection on every probe-bearing land;
#   * the probe's own witnesses, which resolve their corpus through the vault-root
#     name, have to keep resolving it to the draw's own vault, and keep doing it
#     without a missing-environment error;
#   * `architecture/autonomy.md`'s citation has to keep landing on the line that
#     hands the child its vault.
#
# The mechanism is `vault_guards._draw_knob`: the name is exported only where it
# changes the answer — where the draw's vault is not already the directory
# `<home>/obsidian` — and EMPTY where the two routes agree, because an empty value is
# what `app/data_root.py` reads as no override at all and so leaves a test the
# `Path.home()` mechanism it was written against. `child_home` derives the draw's
# home FROM the vault it was shown, so for every draw this probe builds the two
# routes are one directory and the name is empty: `HOME` alone carries the vault.
# --------------------------------------------------------------------------- #

#: One node, run inside the draw, that reads its vault the two ways a vault-reading
#: guard can and refuses from the child's own point of view. Every value it reports is
#: one the draw's process sees, which is what this file cannot get by looking at the
#: parent's own dictionary.
WITNESS_GUARD_SRC = '''"""One node that reads its vault the two ways a vault-reading guard can."""
import os
import sys
from pathlib import Path

import pytest

VAULT = Path("__VAULT__").resolve()
LIVE = Path("__LIVE__").resolve()
REAL_HOME = Path("__REALHOME__")
HOME_VAULT = "__HOME_VAULT__"


def test_both_routes_are_the_draw_vault():
    # (a) the name is still handed down: #5138 fixed the family by emptying the
    # value, and a probe that dropped the key would KeyErrors every witness that
    # still reads it.
    assert "LLOYD_VAULT_ROOT" in os.environ, (
        "the probe stopped handing its draw the vault-root name at all, so a witness "
        "that reads it KeyErrors instead of resolving the corpus (#5138)")
    # (b) the value is empty precisely because the home route already names this
    # vault — the identity `_draw_knob` decides on, and the empty value is what lets
    # a fixture that redirected `Path.home()` answer for the vault again.
    assert os.environ["LLOYD_VAULT_ROOT"] == "", (
        f"the draw exported LLOYD_VAULT_ROOT="
        f"{os.environ['LLOYD_VAULT_ROOT']!r} while `HOME` was already steered at the "
        "same directory: that value is what outranked a fixture's own redirected home")
    # (c) the child's HOME is a farm home inside the probe's scratch root, never the
    # account's — the steered `HOME` is the route 33 of the 267 vault-reading files
    # take, and it is the one that has to carry the vault now.
    home = Path(os.environ["HOME"]).resolve()
    assert str(home).startswith(str(LIVE.parent.parent)), (
        f"HOME={os.environ['HOME']!r} is outside the probe's scratch root")
    assert home != Path(LIVE.parent.parent).resolve(), (
        f"`HOME` is the account's home ({home}), so the draw can read ~/obsidian")
    # (d) `<home>/obsidian` IS the vault the draw was shown, and a write through the
    # documented route lands there. The route is the safe form the guards use —
    # `os.environ.get(...) or Path.home()/"obsidian"` — which is what keeps clause 3
    # true for a draw whose name is empty.
    resolved = Path(os.environ.get("LLOYD_VAULT_ROOT")
                    or (Path.home() / HOME_VAULT)).resolve()
    assert resolved == VAULT, (
        f"the documented route resolved to {resolved}, not the draw's vault {VAULT}")
    # (e) no vault-bearing variable the child is handed names the operator's vault.
    # `PATH` and friends legitimately name the account, so this is about the names
    # that can carry a vault: the two override names, `HOME`, and the scratch roots.
    named_live = sorted(k for k in ("LLOYD_VAULT_ROOT", "LLOYD_VAULT", "HOME",
                                    "PYTHONPATH", "LLOYD_DATA")
                        if str(REAL_HOME / HOME_VAULT) in (os.environ.get(k) or ""))
    assert not named_live, (
        f"the draw handed its child the operator's ~/obsidian through {named_live}")
    # (f) a write through that route lands in the draw's vault.
    (resolved / "written-by-the-draw.md").write_text("mirror\\n")
    # (g) and `app.data_root.vault_root()`, the other of the two routes the
    # architecture page names, agrees: one vault per draw, which is what
    # `probe_home`'s docstring claims and what the 34 knob-honouring files rely on.
    sys.path.insert(0, "__LLOYD__")
    from app.data_root import vault_root
    assert vault_root().resolve() == VAULT, (
        f"`vault_root()` resolved to {vault_root().resolve()}, not {VAULT}")
'''

#: The idiom the #5138 family's fixtures use, one node: a fixture that sandboxes the
#: vault by patching `pathlib.Path.home`, the shape of
#: `tests/test_dashboard_sections.py:41-47`'s `vault` and `tests/test_prefetch.py`'s
#: `vault_home`. Before #5138 the name the draw exported outranked this patch: the
#: fixture wrote its files under its own directory, the code under test read the
#: mirror, and the assert saw an empty board — `assert [] == ['stale']` in
#: `test_overdue_tasks_are_not_reported_as_upcoming`.
HOME_FIXTURE_SRC = '''"""One node of the #5138 family: a home-redirecting vault fixture."""
import sys
from pathlib import Path

import pytest


@pytest.fixture()
def vault(tmp_path, monkeypatch):
    """The `tests/test_dashboard_sections.py` fixture, verbatim in shape."""
    home = tmp_path / "home"
    (home / "obsidian" / "autonomy").mkdir(parents=True)
    # The spelling that file uses — the base class, so a caller's `Path.home()` is
    # the thing that moves — and the reason a second channel to the vault is fatal:
    # whatever wins `Path.home()` is what the code under test then reads.
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    return home / "obsidian"


def test_the_fixture_redirects_the_code_under_test(vault):
    sys.path.insert(0, "__LLOYD__")
    from app.data_root import vault_root
    (vault / "autonomy" / "task.md").write_text("stale\\n")
    # What every node of the family asserts: the code under test reads what the
    # fixture wrote. Red inside #5138's mirrored draw, green outside it.
    assert vault_root() == vault, (
        f"the fixture redirected home to {vault} but `vault_root()` answered "
        f"{vault_root()} — the draw's exported name outranked the patch (#5138)")
    assert (vault_root() / "autonomy" / "task.md").read_text() == "stale\\n"
'''


def _draw_tree(root: Path, src: str, *, vault: Path, live: Path) -> Path:
    """A scratch code tree holding one guard file, shaped like a probe target.

    The guard's `parents[1]` is that tree, which is what `_run_selection` puts on
    `PYTHONPATH`; the real checkout is named explicitly because this tree is a
    directory of guard files rather than a checkout, and in a real probe the tree IS
    the checkout, so `__LLOYD__` is then the same directory the draw runs in.
    """
    tree = root / "tree"
    (tree / "tests").mkdir(parents=True, exist_ok=True)
    (tree / "conftest.py").write_text("")
    (tree / "tests" / "test_guard.py").write_text(
        src.replace("__VAULT__", str(vault)).replace("__LIVE__", str(live))
        .replace("__HOME_VAULT__", VG.HOME_VAULT_NAME)
        .replace("__REALHOME__", str(Path.home())).replace("__LLOYD__", str(_REPO)))
    return tree


def _farm_mirror(tmp_path: Path, live_vault: Path, rel: str) -> Path:
    """A pre-land mirror of `live_vault`, laid down the way `agreement` lays one down."""
    home = tmp_path / "farm"
    home.mkdir()
    VG.probe_home(home, lloyd_target=_REPO)
    mirror = home / VG.HOME_VAULT_NAME
    VG.baseline_vault(mirror, live_vault, [rel])
    assert mirror.is_dir() and not mirror.is_symlink(), (
        "a farm mirror is a REAL directory, which is what tells `_draw_knob` that "
        "exporting the vault-root name would add a second answer rather than the only "
        "one — the symlinked fallback is for a renamed mirror")
    return mirror


def _scratch_corpus(tmp_path: Path, live_vault: Path, rel: str) -> Path:
    """A corpus OUTSIDE any farm home, the shape `agreement --vault-root` is shown.

    `child_home` still derives a home for it — `<corpus-parent>/<child home>/obsidian`
    symlinked to the corpus — so the two routes are one directory here too, through a
    symlink rather than a name match. That is why `_draw_knob` compares resolved
    paths: a string comparison would call these two directories different and hand
    the draw the knob that re-breaks the family.
    """
    corpus = tmp_path / "corpus-vault"
    VG.baseline_vault(corpus, live_vault, [rel])
    home, err = VG.child_home(corpus)
    assert err is None, err
    assert (corpus.parent / VG.CHILD_HOME_NAME / VG.HOME_VAULT_NAME).is_symlink(), (
        "a renamed corpus is reached by the home route through a symlink, which is "
        "the case `_draw_knob` has to resolve rather than compare as strings")
    return corpus


def _one_draw(tree: Path, vault: Path, data_root: Path) -> dict:
    """One real `_run_selection`, serial, over a tree of a single guard file.

    `workers=1` because the point is the environment the child is handed, not the
    parallelism, and a one-file draw under xdist spends longer booting controllers
    than it spends on the node. The budget is this draw's own ceiling, which is the
    shape `agreement` uses when it has no larger budget to divide.
    """
    return VG._run_selection(Path(sys.executable), tree, ["tests/test_guard.py"],
                             vault, data_root, "not llm and not slow", 600.0, workers=1)


def _live_vault(tmp_path: Path) -> Path:
    live_vault = tmp_path / "live-vault"
    (live_vault / "autonomy").mkdir(parents=True)
    (live_vault / "autonomy" / "task.md").write_text("live\\n")
    return live_vault


def _assert_one_green(out: dict, why: str) -> None:
    assert out["ran"] == 1, f"{why}: ran {out['ran']} node(s). {out['note']} {out['excerpt']}"
    assert out["failed"] == [], f"{why}: {out['excerpt']}"


def test_a_home_redirecting_fixture_is_green_inside_a_real_mirrored_draw(tmp_path):
    """#5138's clause 1, run the way the probe runs it.

    The node inside the draw is the family's shape — a fixture that patches
    `Path.home` — and the draw is `_run_selection` itself with `probe_home`'s farm
    home and a whole-vault mirror: the environment that made 34 of the item's 74
    nodes red at `2b2dd8c0e` and 1 green. It passes, and it passes for the reason the
    item asked for, which the node itself asserts: the fixture's redirect is the
    answer `vault_root()` gives.
    """
    live_vault = _live_vault(tmp_path)
    mirror = _farm_mirror(tmp_path, live_vault, "autonomy/task.md")
    tree = _draw_tree(tmp_path, HOME_FIXTURE_SRC, vault=mirror, live=live_vault)

    _assert_one_green(_one_draw(tree, mirror, tmp_path / "probe-data"),
                      "the family's fixture is still red inside a mirrored draw")


def test_the_prober_hands_its_child_one_vault_and_still_clears_the_knob(tmp_path):
    """#5138's clauses 2 and 3, answered from inside the child.

    The name stays in the draw's environment — a probe that deleted the key would
    send every witness that reads it into a missing-environment error, the worse
    trade the item refuses — and it is EMPTY, because `HOME` already names the
    draw's vault and a second channel could only contradict a fixture that redirected
    the home. `<home>/obsidian`, the documented safe route, and `vault_root()` are
    then one directory, and none of the three is the live vault.
    """
    live_vault = _live_vault(tmp_path)
    mirror = _farm_mirror(tmp_path, live_vault, "autonomy/task.md")
    tree = _draw_tree(tmp_path, WITNESS_GUARD_SRC, vault=mirror, live=live_vault)

    _assert_one_green(_one_draw(tree, mirror, tmp_path / "probe-data"),
                      "the draw's own child refused the environment it was handed")
    assert (mirror / "written-by-the-draw.md").read_text() == "mirror\n", (
        "a guard writing through the documented vault route did not write into the "
        "draw's mirror")
    assert not (live_vault / "written-by-the-draw.md").exists(), (
        "the draw wrote the live vault, so ~/obsidian is reachable from inside a probe")


def test_a_corpus_outside_the_farm_home_is_still_the_draws_only_vault(tmp_path):
    """#5138's clause 3, from the side the fix must not break: a renamed corpus.

    `agreement --vault-root`, and every witness in this file that hands `agreement` a
    scratch vault, show the probe a vault that is not named `obsidian`. The name still
    may not be the second answer — `child_home` derives a farm home for that corpus
    and symlinks its `obsidian` to it, so the two routes are one directory through a
    symlink and `_draw_knob`'s identity test has to follow it. Compare strings and
    this draw exports the knob again, which is the family back; compare directories
    and the guard's own write proves which corpus it was reading.
    """
    live_vault = _live_vault(tmp_path)
    corpus = _scratch_corpus(tmp_path, live_vault, "autonomy/task.md")
    tree = _draw_tree(tmp_path, WITNESS_GUARD_SRC, vault=corpus, live=live_vault)

    _assert_one_green(_one_draw(tree, corpus, tmp_path / "probe-data"),
                      "a symlinked corpus no longer resolves to one vault for its draw")
    assert (corpus / "written-by-the-draw.md").read_text() == "mirror\n", (
        "the guard wrote somewhere other than the corpus it was shown")
    assert not (live_vault / "written-by-the-draw.md").exists(), (
        "a draw over a scratch corpus wrote the live vault")


def test_the_probers_env_still_names_the_knob_the_architecture_page_cites():
    """#5138's clause 4, on the sentence `architecture/autonomy.md` builds from it.

    `tests/test_architecture_coverage_doc_claims.py` requires that page's
    `scripts/automod/vault_guards.py:NNN` citation to land on a line naming the knob.
    The line still names it — #5138 changed the value the key gets, not the key — and
    the page's claim that the probe hands its child the vault down both routes
    "each naming the same directory" is now true by construction, which is what
    `_draw_knob` decides.
    """
    doc = (_REPO / "architecture" / "autonomy.md").read_text(encoding="utf-8")
    cited = sorted(set(re.findall(r"scripts/automod/vault_guards\.py:(\d+)", doc)), key=int)
    assert cited, "architecture/autonomy.md cites no line of the probe at all"
    lines = (_REPO / "scripts" / "automod" / "vault_guards.py").read_text(
        encoding="utf-8").splitlines()
    named = []
    for n in cited:
        assert 1 <= int(n) <= len(lines), (
            f"architecture/autonomy.md cites scripts/automod/vault_guards.py:{n}, past "
            f"the end of a {len(lines)}-line file")
        if "LLOYD_VAULT_ROOT" in lines[int(n) - 1]:
            named.append(lines[int(n) - 1].strip())
    assert named, ("no line architecture/autonomy.md cites still names "
                   "`LLOYD_VAULT_ROOT`, so the page's two-routes sentence has nothing "
                   "to point at")
    assert any("_draw_knob" in t for t in named), (
        f"the cited line reads {named!r}: it names the knob but not the rule that "
        "decides what the probe's child gets in it (#5138)")


def test_the_vault_name_is_handed_only_when_it_moves_the_answer(tmp_path):
    """#5138's clause 1 biconditional, pinned on the value and not on a draw.

    Both end-to-end nodes above can only ever see the EMPTY arm, because
    `_run_selection` derives the child's home FROM the vault it is shown: for the
    probe's own draws `<home>/obsidian` already is that directory. So the half of the
    rule that keeps the probe's witnesses alive has to be pinned at the decision
    itself — the name is empty exactly when `<home>/obsidian` IS the draw's vault, and
    non-empty whenever it is another directory. A knob that were always empty would
    strand every corpus reached some other way, including the one the gate's canary
    runs; a knob that were always the path is the #5138 family back. `app/data_root.py`
    reads an empty value as no override at all and falls through to
    `Path.home()/"obsidian"`, which is the route a home-redirecting fixture patches —
    and a fresh-process child proving that fall-through reaches the draw's mirror is
    `test_the_prober_hands_its_child_one_vault_and_still_clears_the_knob`.
    """
    home = tmp_path / "farm"
    mirror = home / VG.HOME_VAULT_NAME
    mirror.mkdir(parents=True)
    # (a) the arm every probe draw is in: the name adds nothing to HOME, so it is empty.
    assert VG._draw_knob(mirror, home) == "", (
        "the draw exported a vault name that only repeated what HOME already said, "
        "which is the second answer that outranks a fixture's redirected home (#5138)")
    # (b) a corpus in another directory: the name is the only thing that can reach it.
    elsewhere = tmp_path / "elsewhere" / "corpus"
    elsewhere.mkdir(parents=True)
    assert VG._draw_knob(elsewhere, home) == str(elsewhere), (
        "a corpus no home can reach was handed no name, so the draw would read the "
        f"farm home's empty `{VG.HOME_VAULT_NAME}` instead of the copy under audit")
    # (c) the renamed corpus `child_home` points at through the symlink it builds: one
    # directory through that link, which only a resolved comparison can call so — a
    # string compare would call it two and re-export the knob that breaks the family.
    corpus = tmp_path / "scratch" / "renamed-vault"
    corpus.mkdir(parents=True)
    derived, err = VG.child_home(corpus)
    assert err is None, err
    # Both arms of `child_home -> tuple[Path | None, str | None]` are narrowed here, not
    # just the error: the edge that returns no error is the edge that returns a real
    # home, and the two lines below would be an Optional operand if that ever changed.
    assert derived is not None, "child_home reported no error and no home"
    assert (derived / VG.HOME_VAULT_NAME).is_symlink(), (
        "child_home stopped building the symlink, so the case below is no longer the "
        "one it claims to be")
    assert VG._draw_knob(corpus, derived) == "", (
        "the corpus reached through child_home's own symlink was handed a name, so "
        "every fixture that patches Path.home inside that draw reads the mirror")


# ── #5212 — what a probe may take, and what a land costs, are derived not remembered ──
#
# `135e49652` (#5121, 2026-12-11) raised `PROBE_BUDGET_CEILING_S` 900.0 → 1200.0 and
# touched only the assignment plus its own comment. Two sentences elsewhere kept printing
# the old figure as current — `probe_wall_bound`'s widest-hold clause, and
# `_vault_land_bounded`'s "at the measured median, costs 900 s" — and no node read either
# docstring, so the bump ORPHANED them instead of reddening them. These three nodes are
# the missing readers: each recomputes from the source of truth instead of quoting prose.


def test_the_widest_stated_probe_bound_is_the_sum_of_the_constants_it_names(tmp_path):
    """#5212 clauses 1, 2 and 5: the stated bound is derived, and prints no frozen value.

    (a) The ARITHMETIC, recomputed rather than quoted. The widest hold is the widest
    budget a probe can be granted, plus the widest queue it can wait, plus the two reap
    terms — four constants, nothing else. This node adds those four itself, so a bump of
    any of them moves a number HERE instead of quietly invalidating a sentence THERE:
    `135e49652` (#5121, 2026-12-11) raised `PROBE_BUDGET_CEILING_S` 900.0 → 1200.0 and the
    docstring's stated total was left 300.0 s short of the function beside it. No total is
    written into this docstring either, for the same reason. The queue is driven to its
    outer cap by a synthetic ledger rather than read off the live one: the widest hold is a
    property of the constants, not of what the last land happened to wait.

    (b) The PROSE. `probe_wall_bound`'s docstring is where a caller is sent to read the
    total: `agreement` quotes it as the bound, and the caller above that — the synchronous
    `VR.land(...)` arm of `agent_mcp/automod.py::_vault_land_bounded` — waits on it with no
    outer timeout of its own. So the docstring is pinned to NAME the four constants in its
    widest-hold clause and to print none of their values. The ban is measured against the
    constants themselves, plus 900 and 3304, the two figures the last bump orphaned, so
    neither can come back dressed as the old number.
    """
    import re

    from scripts.automod.gate import Gate

    # (a) the sum, derived from the constants it is made of.
    hold_ledger = _budget_ledger(tmp_path, [_drawn_row(9000.0)], name="widest.jsonl")
    assert VG.probe_queue_ceiling(ledger=hold_ledger) == Gate.SERIAL_MAX_WAIT, (
        "the queue did not run to the gate's own cap, so the total below is not the "
        "widest hold and this node would be proving a narrower bound than it claims")
    widest = VG.probe_wall_bound(VG.PROBE_BUDGET_CEILING_S, ledger=hold_ledger)
    assert widest == (VG.PROBE_BUDGET_CEILING_S + Gate.SERIAL_MAX_WAIT
                      + VG.GROUP_TERM_GRACE_S + VG.REAP_DRAIN_S), widest

    # (b) the sentence that states it to a reader.
    doc = VG.probe_wall_bound.__doc__
    assert doc, "probe_wall_bound lost the docstring that carries the stated bound"
    flat = re.sub(r"\s+", " ", doc)
    at = flat.find("the widest")
    assert at >= 0, "the docstring no longer states its widest hold at all"
    clause = flat[at:at + 500]
    for name in ("PROBE_BUDGET_CEILING_S", "Gate.SERIAL_MAX_WAIT",
                 "GROUP_TERM_GRACE_S", "REAP_DRAIN_S"):
        assert name in clause, f"the widest-hold clause no longer names {name}: {clause}"
    for word in ("budget", "queue", "reap"):
        assert word in clause, f"the widest-hold clause stopped saying what {word} costs"
    frozen = re.search(r"\d+(?:\.\d+)?\s*s of (?:budget|queue|reap)", clause)
    assert frozen is None, (
        f"the widest-hold clause froze a constant's value ({frozen.group(0)!r}) — naming "
        "the constants is what keeps this sentence true across a bump, which is exactly "
        "what 900.0 s of budget was not")
    for figure in (f"{VG.PROBE_BUDGET_CEILING_S:g}", f"{Gate.SERIAL_MAX_WAIT:g}",
                   f"{widest:g}", "900", "3304"):
        assert figure not in flat, (
            f"probe_wall_bound's docstring prints {figure!r}: a value here is the value "
            "the next bump orphans, and the node above is why the names are enough")


def test_the_handback_says_what_a_land_costs_by_derivation_not_by_memory():
    """#5212 clause 3: `_vault_land_bounded` points at the derived cost, not a remembered one.

    The sentence this node exists over claimed `vault_round.land` "at the measured median,
    costs 900 s" with no date on it. The helper that measures that median
    (`state.vault_land_duration_stats`, over the newest `VAULT_LAND_STATS_WINDOW` lands)
    answered 1726.7 s on the day #5212 was triaged — the prose was not merely undated, it
    was 1.9x wrong, and it disagreed with the `land_duration` key the same module hands
    the caller it was talking about. So the pin is: no cost or median stated as a literal
    seconds figure in that docstring, and the derived helper named in its place.

    This is the same rule #4763 wrote for `vault_land_duration_note` — "keep the numbers
    out of this function's own text" — applied to the one other place the loop quotes a
    land's cost from memory.
    """
    import re

    from agent_mcp import automod as AM

    doc = AM._vault_land_bounded.__doc__
    assert doc, "_vault_land_bounded lost the docstring that justifies the bound"
    flat = re.sub(r"\s+", " ", doc)
    assert re.search(r"costs\s+[\d.]+\s*s", flat) is None, (
        "the bound is justified by a remembered cost again; derive it or date it")
    assert re.search(r"median[^\d.]{0,40}\d+(?:\.\d+)?\s*s", flat) is None, (
        "a median cost is stated as a literal here, which is the figure "
        "`state.vault_land_duration_stats` exists to answer instead")
    assert "vault_land_duration_stats" in flat, (
        "the docstring no longer says where the real figure comes from")


def test_the_handback_bound_keeps_its_dated_november_cohort_as_provenance():
    """#5212 clause 4: `VAULT_LAND_HANDBACK_SECONDS` keeps the cohort it was set against.

    The 900.0 s median INSIDE this comment is not the same kind of claim as the one the
    node above removes: it names its population and its month ("the 165 `vault_land` rows
    dated November 2026 in `promotions.jsonl`"), so it stays true whatever a land costs
    now, and it is the provenance for why the bound is 120 s and not a tenth of the
    ceiling. Dated history is kept; undated current-ness is what goes. This node is the
    difference written down, because the two sentences are otherwise one `git revert`
    apart and a future reader cannot tell which is which.
    """
    import inspect

    from agent_mcp import automod as AM

    assert AM.VAULT_LAND_HANDBACK_SECONDS == 120.0, AM.VAULT_LAND_HANDBACK_SECONDS
    src = inspect.getsource(AM)
    assert "dated November 2026" in src, (
        "the bound's provenance lost the cohort it was measured over, so the next "
        "reader has a dated figure with nothing to date it to")
    assert "900.0 s median" in src, (
        "the dated cohort's own measurement was deleted rather than dated")


def test_the_guards_row_names_known_env_failures_without_changing_the_candidate(monkeypatch):
    """#5148 clauses 3-4: row-level pinned ids, an unchanged candidate key set.

    The candidate draw may already have been split by `vault_guards`, so its pinned ids can
    be in `known_env_failed` rather than `failed`. The projection reads the current pinned
    list in either shape; an empty list adds neither key, and a monkeypatched list names
    the node without adding anything to `candidate`.
    """
    pinned = "tests/test_guard.py::test_environment"
    other = "tests/test_guard.py::test_real"

    def row_with(candidate):
        return V._guards_row({
            "state": "checked", "refuse": False, "seconds": 1.0,
            "candidate": candidate,
        })

    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", ())
    empty = row_with({"ran": 2, "failed": [pinned, other],
                      "seconds": 1.0, "files": 1})
    assert "known_env_failed_count" not in empty
    assert "known_env_failed" not in empty
    assert set(empty["candidate"]) == {"ran", "failed", "seconds", "files"}
    assert empty["candidate"]["failed"] == 2

    monkeypatch.setattr(VG, "KNOWN_ENV_FAILURES", (pinned,))
    pinned_row = row_with({"ran": 2, "failed": [pinned, other],
                           "seconds": 1.0, "files": 1})
    assert pinned_row["known_env_failed_count"] == 1
    assert pinned_row["known_env_failed"] == [pinned]
    assert set(pinned_row["candidate"]) == {"ran", "failed", "seconds", "files"}
    assert pinned_row["candidate"]["failed"] == 2

    split = VG._known_env_split([pinned, other])
    split_row = row_with({"ran": 2, "failed": split["failed"],
                          "known_env_failed": split["known_env_failed"],
                          "seconds": 1.0, "files": 1})
    assert split_row["known_env_failed_count"] == 1
    assert split_row["known_env_failed"] == [pinned]
    assert set(split_row["candidate"]) == {"ran", "failed", "seconds", "files"}
