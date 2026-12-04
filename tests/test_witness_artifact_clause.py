"""#1869: a measurement witness that lives in no history gets an archive demand.

A measurement item's claim is a number read off a live store — rows of a jsonl,
a count out of a db — and those paths sit under the data root, where
`git rev-parse --show-toplevel` exits 128 (`fatal: not a git repository`) while
`~/lloyd` and `~/obsidian` each report a toplevel. The bytes a claim was read
off therefore have no history anywhere: #1621's 44-row report sat on one disk
until #1756 committed it to `backlog/data/…jsonl` at `5c5e6826`. #1756's owed
ruling (2026-09-30T02:14:09, run `20260929_190733_owedcheck_16ba`) settled the
policy — a standing rule on the item-authoring side, not the review prompt — so
the rule is a function on the path that writes a confirmed verdict
(`add_witness_artifact_clause`, called from `record_verdict` after
`cap_new_clauses`), not a prompt bullet: four of this item's five checks are
behaviour of the emitted clause list.

Since #2289 that path writes the demand to the item's OWED list, not its graded
`acceptance_clauses`: the demand orders a vault commit, which no code round's
diff can contain. Everything else here is unchanged by that move — the trigger,
the wording, the skips and the cap are the same rules #1869 filed, and #2267
bounded them — and where the destination is what a node is about, the node says
so and cites #2289. #2382 closed the gap that move left behind: a witness whose
bytes are over `WITNESS_MAX_BYTES` was dropped by a bare `continue`, so nothing said
what such a store IS owed — one extract demand under the bound, owed rather than
graded. Those nodes are the section at the foot of this file, and the cap that gates
the new note is pinned in `test_clause_budget.py`.

Magnitude at filing: 6 open items under `~/obsidian/backlog/*.md` cite an
out-of-tree bytes path and 0 of them name a vault artifact, so the rule is
prospective. Its stated limit holds too: the trigger is a probe on a path the
item NAMES, so an item quoting a store's numbers with no path at all is
unreachable by it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.automod import backlog as B, cluster as CL, state as S


def write_item(d: Path, item_id, *, status="draft", days_old=100, tags=("backlog",),
               name=None, body="Do the thing.", extra=None) -> Path:
    name = name or f"Item {item_id}"
    created = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    fm = {"status": status, "priority": "medium", "created": created,
          "board": "lloyd", "tags": list(tags), **(extra or {})}
    p = d / f"{item_id}-{name.lower().replace(' ', '-')[:30]}.md"
    p.write_text(f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# {name}\n\n{body}\n",
                 encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(CL, "CLUSTERS_PATH", tmp_path / "clusters.json")
    # #2513: since this round the emitter asks the VAULT whether a witness name is
    # already taken before it writes a demand. Every node here therefore runs
    # against an empty temporary vault unless it puts bytes in one itself with
    # `_vault_witness`; pointed at `~/obsidian` the expectation of every existing
    # node would move whenever an unrelated item committed a file into
    # `backlog/data/`, which is the very coupling that made main red.
    (tmp_path / "vault" / "backlog" / "data").mkdir(parents=True)
    monkeypatch.setattr("app.paths.VAULT_ROOT", tmp_path / "vault")
    return d


def _fm(path: Path) -> dict:
    return B._split_frontmatter(path.read_text())[0]


def _witness(tmp_path: Path, name: str = "iv-metrics.jsonl") -> Path:
    """A witness where a witness lives on the live box: under the data root,
    in a directory no git tree covers."""
    d = tmp_path / "lloyd-data" / "_pipeline" / "reflection"
    d.mkdir(parents=True)
    p = d / name
    p.write_text('{"llm_calls": 164, "miss_rate": null}\n' * 17)
    return p


def _git_repo(tmp_path: Path) -> Path:
    """A real repository, so 'inside a tree' is the probe's own answer and not
    this file's assertion about a path string."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "data").mkdir()
    (repo / "data" / "report.jsonl").write_text('{"rows": 17}\n')
    return repo


def _git_commit(repo: Path, *rel_paths: str) -> None:
    """Put `rel_paths` under history for real, so a test may call them tracked.

    `in_git_tree` answers about a repository's WORKING TREE (`git rev-parse
    --show-toplevel`), which a bare `git init` plus one written file already
    satisfies — so a fixture that calls its copy "committed" while only writing
    it has pinned less than its prose claims. The witness rule's premise is that
    no history covers the bytes, so the in-tree copy here is committed and the
    caller asserts it with `git ls-files`.
    """
    subprocess.run(["git", "-C", str(repo), "add", "--", *rel_paths],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo),
                    "-c", "user.email=tests@lloyd.local", "-c", "user.name=Lloyd Tests",
                    "commit", "-q", "-m", "test fixture: pin the witness bytes"],
                   check=True, capture_output=True)


# The item as triage writes it: the witness path is in the body, and no clause
# says where its bytes go.
_BODY_1869 = ("Live run 2026-09-30 over `{witness}` printed 17 rows with "
              "`miss_rate` null in 9. The change is display-only.")
_AUTHORED = ["the printed count is pinned by a test — tests/test_x.py"]


def test_a_witness_in_no_git_tree_gains_one_clause_with_a_path_and_a_command(tmp_path):
    """Clause 1: the added clause carries both halves — where the bytes go, and
    how to recompute the quoted report from the committed bytes.

    The default probe is the production one, run against a real directory that
    no repository covers, so the trigger is measured rather than injected.
    """
    witness = _witness(tmp_path)
    assert B.in_git_tree(witness) is False, "fixture must sit outside every tree"
    assert B.in_git_tree(Path(__file__)) is True, "the probe works at all"

    before = list(_AUTHORED)
    out = B.add_witness_artifact_clause(_AUTHORED, _BODY_1869.format(witness=witness))

    assert len(out) == 2, f"exactly one clause is added, got {out}"
    assert out[0] == before[0], "the authored clause is kept first, untouched"
    assert _AUTHORED == before, "the caller's list is never mutated in place"
    added = out[1]
    artifact = f"{B.WITNESS_ARTIFACT_DIR}/{witness.name}"
    assert artifact == "backlog/data/iv-metrics.jsonl", artifact
    assert artifact in added, added
    assert f"`wc -l -c < {artifact}`" in added, (
        f"the clause must carry a shell command over the COMMITTED bytes, not a "
        f"promise to re-measure, and it must be the byte-varying form (#2267): "
        f"{added}")
    assert str(witness) in added, "and it names the witness it is archiving"
    assert len(added) <= B.CLAUSE_MAX_CHARS, "it survives clean_clauses intact"


def test_evidence_that_all_sits_in_a_git_tree_returns_the_list_unchanged(tmp_path):
    """Clause 2: nothing is invented when the bytes already have a history.

    The paths are inside a real `git init`'d repo and the real probe answers,
    so an unchanged list is the rule declining to fire, not the probe failing
    to find anything.
    """
    repo = _git_repo(tmp_path)
    in_tree = [repo / "data" / "report.jsonl", repo / "notes.txt", Path(__file__)]
    for p in in_tree:
        assert B.in_git_tree(p) is True, f"{p} is inside a tree"

    text = "Measured over " + ", ".join(f"`{p}`" for p in in_tree) + ": 17 rows."
    out = B.add_witness_artifact_clause(_AUTHORED, text)

    assert out == _AUTHORED, out
    assert not any("backlog/data/" in c for c in out), out


def test_the_trigger_is_the_probe_on_the_witness_not_the_data_root_string(tmp_path):
    """Clause 3: the same path decides differently when the probe does.

    A `~/lloyd-data` path with an injected probe that reports "in a tree" adds
    nothing, and a `tmp_path` witness — which really has no tree — adds the
    clause only when the probe says so. Both directions are needed: the first
    says the rule is not a substring match on the data root, the second says
    it is not keyed to one machine's layout either.
    """
    data_root_witness = "~/lloyd-data/_pipeline/reflection/iv-metrics.jsonl"
    tmp_witness = _witness(tmp_path, "usage-report.jsonl")

    said_in_a_tree = B.add_witness_artifact_clause(
        _AUTHORED, _BODY_1869.format(witness=data_root_witness),
        probe=lambda path: True)
    assert said_in_a_tree == _AUTHORED, (
        f"a path under the data root alone must not fire the rule: {said_in_a_tree}")

    said_no_tree = B.add_witness_artifact_clause(
        _AUTHORED, _BODY_1869.format(witness=tmp_witness), probe=lambda path: False)
    assert len(said_no_tree) == 2, said_no_tree
    assert "backlog/data/usage-report.jsonl" in said_no_tree[1]

    but_in_one = B.add_witness_artifact_clause(
        _AUTHORED, _BODY_1869.format(witness=tmp_witness), probe=lambda path: True)
    assert but_in_one == _AUTHORED, (
        "the probe is the whole trigger; the path's shape decides nothing")


def test_the_real_probe_follows_a_tilde_witness_to_whatever_tree_home_is(tmp_path,
                                                                         monkeypatch):
    """The same clause-3 property with the production probe instead of an
    injected one, so nothing about the trigger is only true of a fake.

    `~` is expanded when the witness is classified, so pointing `HOME` at a
    throwaway directory decides both ways with the shipped `in_git_tree`: an
    out-of-tree home gains the clause, a home that is itself a git repository
    does not. A rule keyed on the literal string `~/lloyd-data` cannot make
    those two differ, since the text is identical.

    Since #1889 the emitter first stats the bytes it would ask a round to copy
    (clause 3 there: existence is checked before a `probe() == False` is read as
    "no history"), so the witness file is written under BOTH homes here. Without
    those bytes the second half would pass for the wrong reason — a missing file
    instead of a tree that has history.
    """
    tilde = "~/lloyd-data/_pipeline/reflection/iv-metrics.jsonl"
    body = _BODY_1869.format(witness=tilde)
    home = tmp_path / "home"
    (home / "lloyd-data" / "_pipeline" / "reflection").mkdir(parents=True)
    (home / "lloyd-data" / "_pipeline" / "reflection"
     / "iv-metrics.jsonl").write_text('{"llm_calls": 164, "miss_rate": null}\n' * 17)
    monkeypatch.setenv("HOME", str(home))

    out = B.add_witness_artifact_clause(_AUTHORED, body)
    assert len(out) == 2 and "backlog/data/iv-metrics.jsonl" in out[1], out

    (tmp_path / "vh").mkdir()
    versioned_home = _git_repo(tmp_path / "vh")
    (versioned_home / "lloyd-data" / "_pipeline" / "reflection").mkdir(parents=True)
    (versioned_home / "lloyd-data" / "_pipeline" / "reflection"
     / "iv-metrics.jsonl").write_text('{"llm_calls": 164, "miss_rate": null}\n' * 17)
    monkeypatch.setenv("HOME", str(versioned_home))
    assert B._witness_target(tilde).is_file(), (
        "the bytes exist here too, so only the probe can be what stops the clause")
    assert B.add_witness_artifact_clause(_AUTHORED, body) == _AUTHORED, (
        "the same path text under a home that is a tree must not fire")


#: #2248's real shape: the sweep's row lives in the data root, and a canonical
#: extract of the SAME basename is already committed in the repo's fixtures.
#: Both facts were in the item, and the generator asked for a third copy anyway.
_PREFIX_MISS = "vllm_prefix_miss_2026-10-01.json"
_IN_TREE_DIR = "tests/fixtures"


def _prefix_miss_shape(tmp_path, monkeypatch):
    """Lay out #2248's shape on disk and return the two path strings.

    The in-tree half is a fixture committed inside a real `git init` repository
    (`_git_commit` runs `git add`/`git commit`, and the callers assert it through
    `git ls-files`), so the default `probe=in_git_tree` is the shipped predicate
    answering about a real tree and the word "committed" here means under
    history. Committing is not what makes the probe answer — it reads the working
    tree — but the rule's premise is that no HISTORY covers the witness bytes, so
    a fixture that calls its pinned copy committed has to have committed it. The
    out-of-tree half is under `$HOME/lloyd-data`, which is not a tree, and both
    files exist so only the basename comparison can be what stops the clause.
    """
    home = tmp_path / "home"
    live = home / "lloyd-data" / "vllm-prefix-miss"
    live.mkdir(parents=True)
    (live / _PREFIX_MISS).write_text('{"date": "2026-10-01", "miss_rate": 0.063}\n')
    monkeypatch.setenv("HOME", str(home))
    repo = _git_repo(tmp_path)
    (repo / _IN_TREE_DIR).mkdir(parents=True)
    committed = repo / _IN_TREE_DIR / _PREFIX_MISS
    committed.write_text('{"date": "2026-10-01", "miss_rate": 0.063}\n')
    _git_commit(repo, f"{_IN_TREE_DIR}/{_PREFIX_MISS}")
    return repo, str(committed), f"~/lloyd-data/vllm-prefix-miss/{_PREFIX_MISS}"


def _is_tracked(repo: Path, rel: str) -> bool:
    """True when `git ls-files` in `repo` lists `rel` — the word 'tracked'."""
    return rel in subprocess.run(
        ["git", "-C", str(repo), "ls-files"], check=True,
        capture_output=True, text=True).stdout.split()


#: A basename no checkout on this box can contain, so the temp repository below
#: is the ONLY tree that can supply the pin. The #2248 fixture name cannot carry
#: that claim: `_pinned_candidates` tries a relative citation against the CWD and
#: then against the repository root of the module (witness.py:1025), so inside a
#: real checkout `tests/fixtures/vllm_prefix_miss_2026-10-01.json` also resolves
#: to this repo's own committed fixture, and the skip would fire with or without
#: the temp tree. The control node below uses this name instead, which is what
#: makes the temp tree load-bearing.
_CONTROL_PIN = "witness_pin_control.jsonl"


def test_the_temporary_tree_is_what_pins_the_bytes_a_control_shows(tmp_path, monkeypatch):
    """The temp repo is load-bearing: with a basename no other tree holds.

    Same skip, same default probe, one difference — `witness_pin_control.jsonl`
    exists in the temp repository and nowhere else on the fallback path, so if the
    clause still does not fire then the accepted in-tree path was the temp repo's,
    not the checkout the suite happens to run inside. Without this node the #2248
    shape below would pass in a checkout that carries its own fixture of that name
    and fail in one that does not, while reading as though it had proved the same
    thing both times.
    """
    live_root = Path(B.__file__).resolve().parents[2]
    assert not (live_root / _IN_TREE_DIR / _CONTROL_PIN).exists(), (
        f"positive control: {live_root} must not hold the control basename, or the "
        "fallback candidate, not the temp repo, would be supplying the pin")
    home = tmp_path / "home"
    (home / "lloyd-data" / "_pipeline" / "reflection").mkdir(parents=True)
    (home / "lloyd-data" / "_pipeline" / "reflection" / _CONTROL_PIN).write_text(
        '{"rows": 17}\n' * 3)
    monkeypatch.setenv("HOME", str(home))
    repo = _git_repo(tmp_path)                    # holds data/report.jsonl only
    (repo / _IN_TREE_DIR).mkdir(parents=True)
    pin = repo / _IN_TREE_DIR / _CONTROL_PIN
    pin.write_text('{"rows": 17}\n' * 3)
    _git_commit(repo, f"{_IN_TREE_DIR}/{_CONTROL_PIN}")
    monkeypatch.chdir(repo)
    assert _is_tracked(repo, f"{_IN_TREE_DIR}/{_CONTROL_PIN}")

    clauses = [f"the sweep's real row is in {_IN_TREE_DIR}/{_CONTROL_PIN}"]
    body = _BODY_1869.format(witness=f"~/lloyd-data/_pipeline/reflection/{_CONTROL_PIN}")
    assert B._tree_basenames("\n".join([*clauses, body]), B.in_git_tree) == {_CONTROL_PIN}, (
        "the control basename must be pinned, and by exactly one path")
    assert B.add_witness_artifact_clause(clauses, body) == clauses, (
        "the temp tree's committed copy is what suppressed the clause")
    # And the same witness with the pin removed from the haystack does fire, so
    # the suppression above is the pin's doing rather than the witness's shape.
    assert len(B.add_witness_artifact_clause(_AUTHORED, body)) == 2, (
        "drop the in-tree citation and the very same bytes gain a clause")


def test_a_basename_already_pinned_inside_a_git_tree_gains_no_clause(tmp_path,
                                                                     monkeypatch):
    """#2267 clause 1: bytes pinned by a tracked path are not a missing witness.

    The generator's own premise is "no history covers these bytes". Once a clause
    or the item text names a path `in_git_tree` accepts whose basename is the
    candidate's, that premise is false for this witness, and the clause ordering a
    copy asks a round to add a second, competing home for the same figures — which
    is what #2248 survived only because the grader marked the demand
    `unsatisfiable` and an amendment was ratified.

    Which tree answers here is #2248's real ambiguity, not this file's: the
    relative citation resolves against the CWD (the temp repo, chdir'd below) and,
    through `_pinned_candidates`' second candidate, against the checkout the suite
    runs in — which has its own committed `tests/fixtures/vllm_prefix_miss_*.json`.
    Both are committed copies, so the claim below holds either way. The node that
    isolates the temp tree, by naming a basename no other tree holds, is
    `test_the_temporary_tree_is_what_pins_the_bytes_a_control_shows` above, and it
    is what stops this one from passing for a reason it does not name.

    Named in the clause and named only in the body are the same case to this
    generator (both go through `_all_text`), and both are asserted: the re-triage
    stamp that let it fire in #2248 cleared the front matter, so the citation
    living in the body is not a hypothetical.
    """
    repo, committed, out_of_tree = _prefix_miss_shape(tmp_path, monkeypatch)

    in_clause = f"the sweep's real row is in {_IN_TREE_DIR}/{_PREFIX_MISS}"
    monkeypatch.chdir(repo)
    assert B._witness_target(f"{_IN_TREE_DIR}/{_PREFIX_MISS}").is_file(), (
        "positive control: the relative citation resolves from the repo root, so "
        "the skip is reading a real path and not an absent one")
    assert _is_tracked(repo, f"{_IN_TREE_DIR}/{_PREFIX_MISS}"), (
        "and the cited copy is under history, not merely written into a directory "
        "that happens to be a repository — `in_git_tree` cannot tell those apart, "
        "so the fixture has to")
    body = _BODY_1869.format(witness=out_of_tree)
    assert B.add_witness_artifact_clause([in_clause], body) == [in_clause], (
        "the demand re-fired over bytes a tracked fixture already pins")

    body_names_both = (_BODY_1869.format(witness=out_of_tree)
                       + f" The canonical extract sits at {committed}.")
    assert B.add_witness_artifact_clause(_AUTHORED, body_names_both) == _AUTHORED, (
        "the same basename named only in the body must skip too — the re-triage "
        "stamp that fired in #2248 had cleared the front matter")
    assert B._witness_target(out_of_tree).is_file() and not B.in_git_tree(
        B._witness_target(out_of_tree)), (
        "and the candidate really is the un-historied half, or this proves nothing")


def test_a_witness_whose_basename_no_tree_path_names_still_gains_one_clause(
        tmp_path, monkeypatch):
    """#2267 clause 2: the skip is a basename test, never a blanket skip.

    The same layout with the fixture's basename changed by one character must
    still produce exactly one clause naming where the bytes go — otherwise the
    guard would silence every witness demand in a `tests/fixtures`-heavy repo and
    read as a corpus with no un-archived evidence at all.

    The renamed copy is then CITED, by a clause, which is the whole point of the
    node: with nothing in the haystack naming an in-tree path, the generator
    would fire because its pin set is empty and this would pin "no in-tree token
    present" rather than the comparison. The positive control asserts the pin set
    is populated — one basename, and it is not the witness's — so the clause that
    comes out is the skip running against a real pinned copy and declining on the
    difference.
    """
    repo, _, out_of_tree = _prefix_miss_shape(tmp_path, monkeypatch)
    other = "vllm_prefix_miss_2026-09-23.json"
    (repo / _IN_TREE_DIR / _PREFIX_MISS).rename(repo / _IN_TREE_DIR / other)
    _git_commit(repo, f"{_IN_TREE_DIR}/{_PREFIX_MISS}", f"{_IN_TREE_DIR}/{other}")
    monkeypatch.chdir(repo)
    assert _is_tracked(repo, f"{_IN_TREE_DIR}/{other}"), (
        "the different-basename copy is under history too, or the control below "
        "is asserting a tree that holds nothing")

    pin_clause = f"the canonical extract is committed at {_IN_TREE_DIR}/{other}"
    authored = [_AUTHORED[0], pin_clause]
    body = _BODY_1869.format(witness=out_of_tree)
    pins = B._tree_basenames("\n".join([*authored, body]), B.in_git_tree)
    assert pins == {other}, (
        f"the generator must see exactly one pinned basename, the cited copy's: {pins}")

    out = B.add_witness_artifact_clause(authored, body)
    assert len(out) == 3, out
    assert f"backlog/data/{_PREFIX_MISS}" in out[2], out[2]
    assert out[:2] == authored, "the authored clauses are never displaced"


def test_a_witness_beyond_the_size_bound_is_skipped_like_an_absent_one(tmp_path,
                                                                      monkeypatch):
    """#2267 clause 3: a bound named as a constant, applied as a skip.

    A live probe today picks `~/lloyd-data/logs/services/agent-llm-primary.log` —
    3,138,311 bytes when triage measured it, 6,179,560 at this round's own probe
    run, growing and rotating daily — and asks a round to copy all
    of it into a vault directory that already holds 108 MB. The canonical extracts
    this convention actually commits are 169-263 KB, so the bound is 1 MiB: over
    it, no clause is generated and the list comes back as it came in — which is what
    this node can still pin at the DEFAULT route, where there is no owed destination
    and nothing at all can be said. It is no longer the whole rule: under
    `route_to_owed` the same token publishes one extract demand, and
    `test_an_over_bound_witness_publishes_one_owed_note_and_no_clause` (#2382) is
    what pins that. What belongs to this node is the graded list staying untouched
    over the bound, and an unreadable size never becoming a pass.

    A size that cannot be read is a skip too, never a pass: `_witness_within_size_bound`
    answers False on `OSError`, because bytes the generator cannot measure are
    bytes it must not order copied. The node below asserts that branch through a
    dangling symlink, the shape a rotation leaves behind. (End to end the same
    path is already stopped one guard earlier by `_witness_is_on_disk`, so the
    branch has to be asked directly to be pinned at all.)
    """
    assert B.WITNESS_MAX_BYTES == 1_048_576, "the bound is a named constant"
    home = tmp_path / "home"
    services = home / "lloyd-data" / "logs" / "services"
    services.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    body = _BODY_1869.format(witness="~/lloyd-data/logs/services/agent-llm-primary.log")
    big = services / "agent-llm-primary.log"
    big.write_bytes(b"line\n" * (B.WITNESS_MAX_BYTES // 5 + 1))
    assert big.stat().st_size > B.WITNESS_MAX_BYTES, (
        "positive control: the fixture is over the bound, so the skip is what "
        "produced the unchanged list")
    assert B.add_witness_artifact_clause(_AUTHORED, body) == _AUTHORED, (
        "a 3 MB rotating log must not become a copy-this demand")

    big.write_bytes(b"line\n" * 200)
    assert big.stat().st_size < B.WITNESS_MAX_BYTES
    out = B.add_witness_artifact_clause(_AUTHORED, body)
    assert len(out) == 2 and "backlog/data/agent-llm-primary.log" in out[1], (
        "under the bound the same token still fires, so the bound is not a "
        f"blanket skip either: {out}")

    # The unreadable-size branch, asserted as the skip it is. A rotation leaves a
    # name that resolves to nothing behind; `stat()` raises, and the answer must
    # be "not within the bound", because bytes the generator cannot measure are
    # bytes it must not order copied. Asserting True here instead would have the
    # generator ask a round to copy a file no one has ever sized.
    rotated = services / "agent-llm-primary.log.1"
    rotated.symlink_to(services / "agent-llm-primary.log.2026-10-05")
    assert not rotated.is_file(), "positive control: the target really is absent"
    assert B._witness_within_size_bound(rotated) is False, (
        "an unreadable size is a skip, not a pass")
    assert B._witness_within_size_bound(big) is True, (
        "and the readable under-bound case is the one answering True")


def test_the_rederive_command_varies_with_the_committed_bytes(tmp_path):
    """#2267 clause 4: a proving command that can actually disagree.

    Every canonical extract is ONE line — `wc -l` printed 1 for all six
    `tests/fixtures/vllm_prefix_miss_*.json` while their bytes ranged 169,348 to
    263,748 — so the clause's "that output is the figure the item quotes" pinned
    nothing at all: any two extracts passed. The emitted command must therefore
    produce different output for two one-line extracts with different contents,
    which the line count alone never will. Line count is kept beside the byte
    count so the multi-line witnesses that legitimately quote a line figure
    (`session_witness_*.json`, whose own line count IS its figure) keep it.
    """
    a = tmp_path / "extract-a.json"
    b = tmp_path / "extract-b.json"
    a.write_text('{"date": "2026-10-01", "miss_rate": 0.063}\n')
    b.write_text('{"date": "2026-10-01", "miss_rate": 0.063, "window": "7d", '
                 '"calls": 1016}\n')
    for one_line in (a, b):
        assert one_line.read_text().count("\n") == 1, "both are one-line extracts"
    assert subprocess.run(f"wc -l < {a}", shell=True, capture_output=True,
                          text=True).stdout == \
        subprocess.run(f"wc -l < {b}", shell=True, capture_output=True,
                       text=True).stdout == "1\n", (
        "the vacuity this replaces: line count cannot tell these apart")

    out = [subprocess.run(B._rederive_command(str(p), "json"), shell=True,
                          capture_output=True, text=True).stdout
           for p in (a, b)]
    assert out[0] != out[1], f"the command is still vacuous: both printed {out[0]!r}"
    assert out[0].split() == ["1", str(a.stat().st_size)], (
        f"the figure must be readable, not a hash: {out[0]!r}")


def _sqlite_extract(path: Path, docs_rows: int, items_rows: int = 3,
                    delete_from: "int | None" = None) -> Path:
    """A store extract in the shape this convention actually archives.

    Two tables and one index, `docs` carrying `docs_rows` rows and `items`
    `items_rows`, so the schema is identical by construction between any two calls
    and only the DATA moves — the pair the retired `count(*) from sqlite_master`
    figure could not tell apart. `delete_from` drops the `docs` rows at and above
    that id after the insert, and SQLite does not give the pages back without a
    `VACUUM`: the same live row count, inside a bigger body of bytes.
    """
    import sqlite3
    con = sqlite3.connect(path)
    con.executescript("create table items(id primary key, title);"
                      "create table docs(id primary key, body);"
                      "create index ix_docs on docs(body);")
    con.executemany("insert into items values(?,?)",
                    [(i, f"t{i}") for i in range(items_rows)])
    con.executemany("insert into docs values(?,?)",
                    [(i, f"b{i}") for i in range(docs_rows)])
    if delete_from is not None:
        con.execute("delete from docs where id >= ?", (delete_from,))
    con.commit()
    con.close()
    return path


def _rederive_output(artifact, ext: str) -> list[str]:
    """The emitted command's printed figures, run the way a witness is proved.

    The command is the string a round or a person pastes into a shell to show a
    committed extract reproduces an item's figure, so it is run as a shell command
    here rather than reimplemented in Python: the emitted string is the seam, and a
    quoting bug in it is exactly what this file must catch.
    """
    done = subprocess.run(B._rederive_command(str(artifact), ext), shell=True,
                          capture_output=True, text=True)
    assert done.returncode == 0, (done.stdout, done.stderr)
    return done.stdout.split()


def test_the_store_rederive_command_varies_with_rows_not_with_the_schema(tmp_path):
    """#2751 clause 1: a store witness is proved by its data, not its schema.

    `select count(*) from sqlite_master` counts SCHEMA OBJECTS, so every extract of
    one schema printed one figure however different their rows were. Over the pair
    below — `docs` holding 6,967 rows in one file and 7,331 in the other, `items`
    and the index identical — the retired command printed `5` both times (two
    tables, their two autoindexes, one explicit index) while the two files differed
    in size, which is the assertion below rather than a byte count quoted here (the
    figures depend on SQLite's page size). The clause this command is embedded in
    ends "that output is the figure the item quotes", so on a store that sentence
    pinned nothing: the same vacuity #2382 removed from the file branch (`wc -l`
    printed 1 for all six `vllm_prefix_miss_*.json`), sitting in the half of the
    branch that fix never reached.

    The figure is now the total row count — one `INSERT` statement per row in the
    dump the connection produces, so 6,967 + 3 = 6,970 — beside the file's byte
    size, and the pair disagrees for every store extension the convention takes,
    not only the `.sqlite` one triage cited.
    """
    pair = [_sqlite_extract(tmp_path / f"rows-{n}.sqlite", n)
            for n in (6967, 7331)]
    retired = ("python3 -c \"import sqlite3;print(sqlite3.connect('{p}')"
               ".execute('select count(*) from sqlite_master').fetchone()[0])\"")
    vacuous = [subprocess.run(retired.format(p=p), shell=True, capture_output=True,
                              text=True).stdout.split() for p in pair]
    assert vacuous[0] == vacuous[1] == ["5"], (
        "positive control for the premise: the retired figure cannot separate two "
        f"extracts whose rows differ — that is the vacuity being replaced: {vacuous}")
    assert pair[0].stat().st_size != pair[1].stat().st_size, (
        "and the two extracts are not the same bytes under different names")

    for ext in sorted(B._SQL_WITNESS_EXTS):
        one = _sqlite_extract(tmp_path / f"x-{ext}.sqlite", 6967)
        two = _sqlite_extract(tmp_path / f"y-{ext}.sqlite", 7331)
        out = [_rederive_output(one, ext), _rederive_output(two, ext)]
        assert out[0] != out[1], (
            f"a .{ext} extract agrees with itself across 6,967 and 7,331 rows, so "
            f"its figure still reads the schema: {out}")
        assert out[0] == ["6970", str(one.stat().st_size)], (
            f"the figures are the total row count (6,967 + 3 items) beside the byte "
            f"size, readable rather than a hash: .{ext} printed {out[0]}")
        assert out[1][0] == "7334", f"a .{ext} row figure that is not 7,331 + 3: {out[1]}"


def test_two_store_extracts_with_the_same_rows_still_disagree_on_their_bytes(tmp_path):
    """#2751 clause 2: the byte size rides beside the row count, so rows are not the
    only thing an extract has to get right.

    An extract can carry exactly the row count an item quotes and still not be the
    bytes the report was read off: 500 `docs` rows written straight in, and the same
    500 left behind in a file that first held 5,500 of them and had 5,000 deleted
    with no `VACUUM`, have one row figure (503 with `items`) and two file sizes. The
    retired schema count was blind to both; the row count alone would still be blind
    to the second. With the size in the output, an extract reproduces the figure
    only by carrying bytes of its own.
    """
    tight = _sqlite_extract(tmp_path / "tight.sqlite", 500)
    bloated = _sqlite_extract(tmp_path / "bloated.sqlite", 5500, delete_from=500)
    out = [_rederive_output(p, "sqlite") for p in (tight, bloated)]
    assert out[0][0] == out[1][0] == "503", (
        f"the pair must agree on rows for this to be testing bytes: {out}")
    assert int(out[1][1]) > int(out[0][1]), (
        f"the byte size is absent, so a fatter extract could not be caught: {out}")
    for got, path in zip(out, (tight, bloated)):
        assert int(got[1]) == path.stat().st_size, (
            f"the byte figure is not the committed file's size: {got} vs {path}")


def test_the_store_figure_no_longer_reads_the_schema_and_the_file_branch_is_untouched():
    """#2751 clause 3: the store branch changed, the file branch did not.

    Two halves, because the class #2382 named has two branches and only one of them
    was wrong. No `.db`/`.sqlite`/`.sqlite3` figure may come out of
    `sqlite_master` again — the emitted string must not name it at all — and each
    must compute both a row count (`iterdump`) and the file's size
    (`os.path.getsize`). The file branch keeps `wc -l -c < artifact` byte for byte:
    a store fix that also moved the form #2382 settled would silently re-open the
    one-line-extract vacuity in the formats that were already fixed.
    """
    for ext in sorted(B._SQL_WITNESS_EXTS):
        cmd = B._rederive_command(f"{B.WITNESS_ARTIFACT_DIR}/index.{ext}", ext)
        assert "sqlite_master" not in cmd, (
            f"a .{ext} witness reading its schema again: {cmd}")
        assert "iterdump" in cmd and "os.path.getsize" in cmd, (
            f"a .{ext} command with neither the row count nor the byte size: {cmd}")
    for ext in sorted(set(B.WITNESS_EXTS) - set(B._SQL_WITNESS_EXTS)):
        assert B._rederive_command(f"{B.WITNESS_ARTIFACT_DIR}/run.{ext}", ext) == \
            f"wc -l -c < {B.WITNESS_ARTIFACT_DIR}/run.{ext}", (
            f"the file branch #2382 fixed moved for .{ext}")


def test_the_sqlite_command_stays_inside_the_owed_note_budget():
    """#2751 clauses 4 and 5: the longer figure did not buy its room out of the
    fallback sentence.

    `_over_bound_extract_demand` embeds the command in a note that `clean_clauses`
    cuts FROM THE END at `CLAUSE_MAX_CHARS`, so every character the store command
    spends is taken off the closing fallback — the one instruction that stops a
    round ordering a 982 MB store into the vault anyway. The measured budget is 233
    characters of command for the 65-character artifact path the #2382 nodes already
    hand the builder (52 of them basename) and 189 for the 25-character
    `backlog/data/index.sqlite` shape, which is short enough to take the ROOMY
    wording and therefore has to fit that one too.

    What must still be there at the end: the ceiling by constant and by number
    (`WITNESS_MAX_BYTES` = 1,048,576, untouched by this item), both wording forms —
    the short path spelling out `committed to backlog/data/<name>`, the long path
    the compact form — and the fallback last in each, with `clean_clauses` itself
    leaving both notes whole.
    """
    long_artifact = ("backlog/data/"
                     "a-quite-long-live-store-name-that-keeps-going.sqlite")
    spent = len(B._rederive_command(long_artifact, "sqlite"))
    assert 179 < spent <= 233, (
        f"the bound is headroom rather than a bound unless the new figure actually "
        f"spends some of it: the retired command measured 179 characters over this "
        f"artifact path (note 546 of the 600) and this one is {spent}")
    assert len(B._rederive_command("backlog/data/index.sqlite", "sqlite")) <= 189, (
        "the shape that must fit the ROOMY wording outgrew its share")

    assert B.WITNESS_MAX_BYTES == 1_048_576, "the ceiling is not this item's to move"
    limit = f"{B.WITNESS_MAX_BYTES:,}"
    deep_ndjson = ("~/.local/state/lloyd-request-manifests/manifests/"
                   "2026-09-30-deeply-nested-request-manifest-export.ndjson")
    long_store = ("~/lloyd-data/_pipeline/reflection/"
                  "a-quite-long-live-store-name-that-keeps-going.sqlite")
    for worst in (deep_ndjson, long_store):
        note = B._over_bound_extract_demand(worst)
        assert len(note) <= B.CLAUSE_MAX_CHARS, (
            f"{len(note)} chars over {B.CLAUSE_MAX_CHARS} for {worst}: {note}")
        assert note.rstrip(".").endswith("rather than ordering the store"), (
            f"the longer command cut the fallback: {note}")
        assert B.clean_clauses([note]) == [note], (
            f"the truncator the note has to survive cut it: {note}")
        assert worst in note and "WITNESS_MAX_BYTES" in note and limit in note, note
        assert f"{B.WITNESS_ARTIFACT_DIR}/{Path(worst).name}" in note, note

    roomy = B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")
    assert "committed to `backlog/data/index.sqlite`" in roomy, (
        f"the short path lost the roomy wording: {roomy}")
    assert B.clean_clauses([roomy]) == [roomy] and len(roomy) <= B.CLAUSE_MAX_CHARS, (
        f"the roomy note with the store command in it no longer fits: {len(roomy)}")
    assert roomy.rstrip(".").endswith("rather than ordering the store"), roomy

    compact = B._over_bound_extract_demand(long_store)
    assert "committed to" not in compact, (
        f"the long path stopped taking the compact form, so something else gave: "
        f"{compact}")
    assert "extract" in compact.lower(), compact


_BUILD_DIRTY_WAL = '''\
import os, sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("pragma journal_mode=wal")
con.executescript("create table items(id primary key, title);"
                  "create table docs(id primary key, body);")
con.executemany("insert into items values(?,?)", [(i, f"t{i}") for i in range(3)])
con.executemany("insert into docs values(?,?)", [(i, f"b{i}") for i in range(500)])
con.commit()
os._exit(0)  # never closed: SQLite folds the -wal in only on the LAST clean close
'''

#: Rows `_BUILD_DIRTY_WAL` commits, and the figure both commands must print.
_DIRTY_WAL_ROWS = 503


def _dirty_wal_extract(tmp_path: Path, name: str) -> Path:
    """A WAL-mode store extract whose `-wal` still holds uncheckpointed frames.

    This is the state a committed `.db` witness can be found in — SQLite writes
    committed frames to the `-wal`, not to the main file, and only the last
    clean connection close folds them back — and it is the ONLY state in which
    the MODE of an open is observable: on a sidecar-less database every form of
    `connect` reads the same bytes. So the builder hard-exits without closing
    (`os._exit`) to leave the frames where a read-write open will checkpoint them
    into the main file, and asserts here that they really are there. A build that
    left no `-wal` would make every byte-identity claim below true of the
    read-write form too, which is the vacuity this helper exists to refuse.
    """
    script = tmp_path / "build-wal-db.py"
    if not script.exists():
        script.write_text(_BUILD_DIRTY_WAL, encoding="utf-8")
    p = tmp_path / name
    done = subprocess.run([sys.executable, str(script), str(p)],
                          capture_output=True, text=True)
    assert done.returncode == 0, (done.stdout, done.stderr)
    wal = p.parent / (p.name + "-wal")
    assert wal.exists() and wal.stat().st_size > 0, (
        "positive control for the premise: the build left no uncheckpointed "
        "`-wal`, so no open of this file could rewrite its bytes and the "
        "assertion that the read-only form changes nothing would prove nothing")
    return p


def _retired_bare_command(artifact) -> str:
    """The command this file's store branch emitted before #2960, verbatim.

    Kept as a string and not reconstructed from `_rederive_command`, because the
    point of running it is to show the OLD form drifts: a control rebuilt out of
    the new emitter would drift with it and the pair would agree.
    """
    return ("python3 -c \"import sqlite3,os;a='%s';c=sqlite3.connect(a);"
            "print(sum(1 for l in c.iterdump() if l.startswith('INSERT')),"
            "os.path.getsize(a))\"" % artifact)


def test_the_store_command_opens_the_witness_read_only(tmp_path):
    """#2960 clause 3: the store branch opens read-only, and loses no figure.

    `sqlite3.connect(a)` is a READ-WRITE open, and a read-write open of a
    WAL-mode database checkpoints the `-wal` into the main file — so the act of
    proving a committed witness rewrote the witness. The vault's tracked
    `backlog/data/usage.db` is the victim: its frozen blob `4dd64e71`
    (233,472 B, the size #1919's freeze message pins) is no longer in HEAD,
    which holds `0c73fbd5` at 339,968 B. The string must therefore carry the
    read-only URI form for every store extension the convention takes, and
    `uri=True` with it — `?mode=ro` in a PLAIN filename is just a filename to
    SQLite, so the flag is what makes the mode apply and not decoration. The two
    figures #2751 settled on (`iterdump()` INSERT count beside
    `os.path.getsize`) are still what it prints: a read-only open that stopped
    reporting rows would be a fix that broke the clause the command is for.
    """
    for ext in sorted(B._SQL_WITNESS_EXTS):
        cmd = B._rederive_command(f"{B.WITNESS_ARTIFACT_DIR}/usage.{ext}", ext)
        assert "?mode=ro" in cmd and "uri=True" in cmd, (
            f"a .{ext} witness is opened read-write again, so verifying it can "
            f"checkpoint its own -wal into its bytes: {cmd}")
        assert "sqlite3.connect(a)" not in cmd, (
            f"a .{ext} witness still opened by the bare read-write form: {cmd}")
        assert "iterdump" in cmd and "os.path.getsize" in cmd, (
            f"a .{ext} read-only command that no longer prints the row count "
            f"beside the byte size: {cmd}")

        # The string predicates above are only worth having if the string they pin is
        # the thing that decides what happens to a witness. So this node runs both
        # forms over a dirty-WAL twin pair before believing them: the command the
        # emitter emits NOW leaves the twin's md5 alone, and the retired command the
        # `sqlite3.connect(a)` predicate forbids rewrites its twin. A reader who
        # reverts the emitter while editing this assertion's prose therefore fails
        # here on bytes, not just on a substring. (`test_the_read_only_store_command_
        # leaves_a_dirty_wal_witness_untouched` owns the mechanism clause and adds the
        # `-wal`, size and relative-path halves; this is the control that stops the
        # string check from being a text-diffing test.)
        keep, drift = (_dirty_wal_extract(tmp_path, f"shape-{n}.{ext}")
                       for n in ("keep", "drift"))
        keep_md5 = hashlib.md5(keep.read_bytes()).hexdigest()
        shipped = subprocess.run(B._rederive_command(str(keep), ext), shell=True,
                                 capture_output=True, text=True)
        assert shipped.returncode == 0, (ext, shipped.stdout, shipped.stderr)
        assert hashlib.md5(keep.read_bytes()).hexdigest() == keep_md5, (
            f"the command this node just certified read-only by STRING inspection "
            f"changed a dirty-WAL .{ext} witness's md5 ({keep_md5}) — the predicates "
            "above are not the property they name")
        drift_md5 = hashlib.md5(drift.read_bytes()).hexdigest()
        bare = subprocess.run(_retired_bare_command(drift), shell=True,
                              capture_output=True, text=True)
        assert bare.returncode == 0, (ext, bare.stdout, bare.stderr)
        assert hashlib.md5(drift.read_bytes()).hexdigest() != drift_md5, (
            f"the retired bare open left a dirty-WAL .{ext} witness's md5 at "
            f"{drift_md5}, so nothing rewrites these files and the byte assertion "
            "above certifies an event that never happens")


def test_the_read_only_store_command_leaves_a_dirty_wal_witness_untouched(tmp_path):
    """#2960 clause 4: the emitted command cannot move a WAL witness's bytes.

    The clause the string-shape node above cannot reach: `mode=ro` is only worth
    its two characters if the open leaves a dirty WAL alone. Over a WAL-mode
    extract with 503 rows of committed frames still in its `-wal`, the read-only
    form prints the row count and the main file's size, exits 0, and changes
    neither the main file's md5 nor the `-wal` that holds the frames; the
    retired bare form, over a twin built the same way, rewrites the main file and
    consumes the `-wal`. That control is the whole node — measured on this box, the
    drift turned this fixture's 4,096-byte main file into 36,864 while its
    61,832-byte `-wal` went away — because an assertion that the bytes are unchanged
    is worth nothing unless something else demonstrably changes them. The size is
    asserted to GROW, at the exact figure that drift measured: a checkpoint appends
    the WAL's pages, and the vault's own victim moved the same way, `ab50e4bc`
    taking 233,472 B to 339,968 B.

    The main file's byte size is pinned both ways: the read-only form must print
    the size the file had BEFORE the open (the size an item quotes), not a
    post-checkpoint figure, and the file must still be that size afterwards.
    """
    for ext in sorted(B._SQL_WITNESS_EXTS):
        # The artifact carries the extension under test, not `.db` for all three:
        # `_rederive_command` picks its branch from `ext`, so a node that handed it
        # `sqlite3` over a file named `usage.db` would never show a reader what a
        # real `.sqlite3` extract looks like on disk — and SQLite names a
        # `.sqlite`-store's sidecars `foo.sqlite-wal`, which is the shape the vault's
        # two rules do NOT cover (recorded on the item as a gap this item does not
        # take).
        keep, drift = (_dirty_wal_extract(tmp_path, f"usage-{n}.{ext}")
                       for n in ("keep", "drift"))
        retired = _retired_bare_command(drift)
        assert retired != B._rederive_command(str(drift), ext), (
            "the control and the shipped command are the same string, so the "
            "drift measured below is not evidence about the shipped one — the "
            f"emitter has been reverted to it: {retired}")
        keep_bytes, keep_size = keep.read_bytes(), keep.stat().st_size
        # Clause 4's own unit: md5 of the main file, before and after. The byte
        # equality below is the stronger claim; this is the one the clause names, and
        # the one `ab50e4bc` would have failed had anyone printed it.
        keep_md5 = hashlib.md5(keep_bytes).hexdigest()
        keep_wal = (tmp_path / (keep.name + "-wal")).read_bytes()
        done = subprocess.run(B._rederive_command(str(keep), ext), shell=True,
                              capture_output=True, text=True)
        assert done.returncode == 0, (ext, done.stdout, done.stderr)
        assert done.stdout.split() == [str(_DIRTY_WAL_ROWS), str(keep_size)], (
            f"a .{ext} read-only open stopped printing the row count beside the "
            f"pre-open byte size: {done.stdout!r}")
        assert hashlib.md5(keep.read_bytes()).hexdigest() == keep_md5, (
            f"the read-only open of a .{ext} witness changed its md5 "
            f"({keep_md5}) — the clause's own measure")
        assert keep.read_bytes() == keep_bytes, (
            f"the read-only open of a .{ext} witness still rewrote the witness")
        assert (tmp_path / (keep.name + "-wal")).read_bytes() == keep_wal, (
            f"the read-only open of a .{ext} witness consumed its -wal frames")

        drift_bytes, drift_size = drift.read_bytes(), drift.stat().st_size
        drift_md5 = hashlib.md5(drift_bytes).hexdigest()
        ctl = subprocess.run(retired, shell=True, capture_output=True, text=True)
        assert ctl.returncode == 0, (ext, ctl.stdout, ctl.stderr)
        assert hashlib.md5(drift.read_bytes()).hexdigest() != drift_md5, (
            f"positive control: the bare open left a .{ext} witness's md5 at "
            f"{drift_md5}, so nothing rewrote the file and the assertion above about "
            "the read-only form is measuring an event that never happens")
        assert drift.read_bytes() != drift_bytes, (
            f"positive control for the premise: the bare read-write open did NOT "
            f"rewrite a dirty-WAL .{ext} file either, so the byte-identity "
            f"assertion above pins nothing — {drift_size} B unchanged")
        # Growth, not merely difference: a checkpoint APPENDS the WAL's pages, which
        # is why the vault's witness went UP from 233,472 B to 339,968 B in
        # `ab50e4bc` rather than changing in place. Measured on this fixture: 4,096 B
        # before the bare open, 36,864 B after.
        assert drift.stat().st_size > drift_size, (
            f"positive control: the bare open changed a .{ext} witness's bytes "
            f"without growing it ({drift_size} B), so it is not the checkpoint this "
            "mechanism claims — and the clause-4 byte pin below would be answering a "
            "different failure")
        moved_wal = tmp_path / (drift.name + "-wal")
        assert not moved_wal.exists() or moved_wal.stat().st_size == 0, (
            f"the bare open left the -wal standing at "
            f"{moved_wal.stat().st_size if moved_wal.exists() else 'n/a'} B, so the "
            f"checkpoint that moved the bytes above came from somewhere else")

        # And the shape the owed note actually carries: a VAULT-RELATIVE artifact,
        # opened from the directory it is relative to. `file:backlog/data/usage.db`
        # resolves against the opening process's cwd, so an absolute-path test does
        # not cover it, and the fallback command the convention emits is never
        # absolute (#2738: an absolute vault path is refused by the path rails).
        rel = str(keep.relative_to(tmp_path))
        rel_done = subprocess.run(B._rederive_command(rel, ext), shell=True,
                                  capture_output=True, text=True, cwd=tmp_path)
        assert rel_done.returncode == 0, (ext, rel, rel_done.stdout, rel_done.stderr)
        assert rel_done.stdout.split() == [str(_DIRTY_WAL_ROWS), str(keep_size)], (
            f"a .{ext} witness opened by its relative path through the URI form "
            f"printed {rel_done.stdout!r} instead of the row count beside the byte "
            "size — the owed note the reader is given would be unusable")
        assert keep.read_bytes() == keep_bytes, (
            f"the relative-path open of a .{ext} witness rewrote the witness")


#: The four lines the VAULT's `.gitignore` carries for witness sidecars, spelled here so
#: a scratch tree can be swept under exactly the rule the vault carries. The vault does
#: not travel into a round with the code, so the mechanism is measured against this
#: constant and `test_the_vault_index_carries_no_witness_sidecar_anymore` pins the same
#: strings against the real file.
#:
#: The first two are #2960's. The second two are #3230's and they exist because the first
#: two did not cover the witness that went on to leak: `kg.sqlite` grew a `-wal`/`-shm`
#: pair and pre-flight commit `b625896b` ("nightly-reflection: pre-flight 2026-10-24
#: (unattributed dirty state)") put BOTH in the index seven days after #2960 shipped —
#: the recurrence this file's live-vault node exists to catch, arriving one extension
#: outside the reach of a pair whose own vault comment said it was leaving that gap open.
#: `*.sqlite*` and not `*.sqlite`, because `_SIDECAR_RX` below names three extensions
#: (`.db`, `.sqlite`, `.sqlite3`) and a `.sqlite3` frames file would dodge the narrow
#: spelling exactly as `.sqlite` dodged the `.db` pair.
#: `test_the_sqlite_sidecar_pair_holds_a_removal_against_the_next_sweep` is the node
#: that makes the second pair load-bearing rather than merely present; the node of a
#: nearly identical name above is #2960's `.db` scratch node and does not cover `.sqlite`.
_SIDECAR_IGNORE_RULES = ("backlog/data/*.db-wal", "backlog/data/*.db-shm",
                         "backlog/data/*.sqlite*-wal", "backlog/data/*.sqlite*-shm")

#: #2960's pair alone: the rule set the vault actually carried when #3230 was filed, so
#: it is the control a `.sqlite` sidecar has to leak through. A node that asserts the new
#: lines work without running this half cannot tell them from lines that never mattered.
_DB_ONLY_IGNORE_RULES = _SIDECAR_IGNORE_RULES[:2]

#: One path per rule in `_SIDECAR_IGNORE_RULES`, in the same order, every one a sidecar a
#: real vault index has carried — `usage.db-wal`/`-shm` are the pair #2960 untracked,
#: `kg.sqlite-wal`/`-shm` the pair #3230 untracked. Both `check-ignore -v` probes assert
#: the resolved patterns equal `sorted(_SIDECAR_IGNORE_RULES)`, which closes only if each
#: rule resolves for its own path and no path resolves to two rules.
_SIDECAR_PROBE_PATHS = (f"{B.WITNESS_ARTIFACT_DIR}/usage.db-wal",
                        f"{B.WITNESS_ARTIFACT_DIR}/usage.db-shm",
                        f"{B.WITNESS_ARTIFACT_DIR}/kg.sqlite-wal",
                        f"{B.WITNESS_ARTIFACT_DIR}/kg.sqlite-shm")

#: The witness #2960 protects, by the relative path its owed note carries —
#: `WITNESS_ARTIFACT_DIR` plus the one name the vault pins a blob for.
WITNESS_STORE = f"{B.WITNESS_ARTIFACT_DIR}/usage.db"

#: A SQLite sidecar as a file list shows it — the names the engine writes beside an
#: open database. `journal` is the rollback name a non-WAL database uses: #2960's
#: census found none in the vault, and the two shipped rules do not cover it.
_SIDECAR_RX = re.compile(r"\.(?:db|sqlite3?)-(?:wal|shm|journal)$")


def _git(repo: Path, *args: str,
        input: "str | None" = None) -> subprocess.CompletedProcess:
    """`git` in `repo`, with an identity, since a scratch repo has none of its own."""
    return subprocess.run(["git", "-c", "user.name=witness-pin",
                           "-c", "user.email=pin@invalid",
                           "-C", str(repo), *args],
                          input=input, capture_output=True, text=True)


def _git_ok(repo: Path, *args: str) -> str:
    done = _git(repo, *args)
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout


def _witness_sweep_repo(tmp_path: Path) -> Path:
    """A scratch tree in the state #2960 starts from: a witness committed WITH its
    `-wal` and `-shm` beside it, and no ignore rule, which is exactly what
    `~/obsidian` looked like before vault commit `da452331` — the sidecar pair
    included, at the sizes the vault's copies had (an empty `-wal`, a 32,768-byte
    `-shm`). Sweep it and `git add -A` commits the pair forever; that is the
    producer #2960 names.
    """
    repo = tmp_path / "repo"
    data = repo / B.WITNESS_ARTIFACT_DIR
    data.mkdir(parents=True)
    (data / "usage.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 4055)
    (data / "usage.db-wal").write_bytes(b"")
    (data / "usage.db-shm").write_bytes(b"\x00" * 32768)
    (repo / ".gitignore").write_text("", encoding="utf-8")
    _git_ok(repo, "init", "-q", "-b", "main")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-qm", "witness committed with its sidecars")
    return repo


def _sidecars(paths: "list[str]") -> "list[str]":
    return sorted(p for p in paths if _SIDECAR_RX.search(p))


def test_the_shipped_sidecar_rule_holds_a_removal_against_the_next_sweep(tmp_path):
    """#2960 clause 1 and 2's mechanism, measured in a real git tree.

    The vault's index state is not testable from this repo — the vault does not
    travel into a round with the code — but the property the two added lines exist
    for is a git property and the whole fix rests on it: a sidecar that is tracked,
    then removed, must STAY removed against the whole-tree `git add -A` that keeps
    re-committing it (`c3a3f8fd` and `8c56389f`, both "autonomy-data-pipeline:
    pre-flight 2026-10-17 (unattributed dirty state)"). So the sequence the vault
    went through is replayed here: the pair committed, then the two shipped rules
    plus an index removal, then the sweep again with SQLite having put the pair back
    on disk — which is what any open of the witness does, `?mode=ro` included.

    The untrack here keeps the files on disk, which is STRICTER than the route the
    vault took (`git rm`, which unlinks, because that is the only shape
    `automod_vault_land` can stage — the last assertion below is that fact). If the
    rule holds with the bytes still lying there, it holds with them deleted.

    The control is step 5: with the rule lines taken back out, the same sweep re-
    admits both files. An assertion that nothing was re-admitted proves nothing
    until something else demonstrably re-admits them.
    """
    repo = _witness_sweep_repo(tmp_path)
    data = repo / B.WITNESS_ARTIFACT_DIR
    wal, shm = f"{B.WITNESS_ARTIFACT_DIR}/usage.db-wal", f"{B.WITNESS_ARTIFACT_DIR}/usage.db-shm"

    # Step 1, the premise: the sweep has already committed the pair.
    assert _sidecars(_git_ok(repo, "ls-files").split()) == [shm, wal], (
        "positive control for the premise: the scratch repo did not start with the "
        "sidecars tracked, so there was nothing for the rule to keep out")

    # Step 2, the change: the two rules, and the pair out of the index.
    (repo / ".gitignore").write_text("\n".join(_SIDECAR_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    _git_ok(repo, "rm", "-q", "--cached", "--", wal, shm)
    _git_ok(repo, "add", "--", ".gitignore")
    _git_ok(repo, "commit", "-qm", "untrack the sidecars")
    tracked = _git_ok(repo, "ls-files").split()
    assert _sidecars(tracked) == [], (
        f"the untracked sidecars are in the index again: {_sidecars(tracked)}")
    assert f"{B.WITNESS_ARTIFACT_DIR}/usage.db" in tracked, (
        "the witness itself left the index with them — clause 1 asks for the "
        "sidecars gone and the witness kept")
    assert (data / "usage.db-wal").exists() and (data / "usage.db-shm").exists(), (
        "the scratch witness's sidecars vanished from disk, so the state this node "
        "is about (bytes present, index clear) was never measured")
    assert _git_ok(repo, "status", "--porcelain") == "", (
        "a present-and-untracked sidecar shows up as dirty, which is the sweep's "
        "cue to commit it: " + _git_ok(repo, "status", "--porcelain"))
    # `check-ignore -v` prints `<source>:<line>:<pattern>\t<pathname>`. Probed over all
    # four paths and not the two this node untracks, because an equality with the
    # four-rule constant closes only if each rule resolves for a path of its own and none
    # resolves to two. `--no-index` matches the witness probe in the vault node and is not
    # load-bearing at this point in this tree: none of the four paths is tracked here yet,
    # and a path that is merely absent still prints its rule either way. What the flag
    # protects against is trackedness, which
    # `test_check_ignore_goes_silent_on_a_tracked_sidecar_without_no_index` demonstrates
    # in a tree that actually has a tracked sidecar.
    named = _git_ok(repo, "check-ignore", "--no-index", "-v",
                    *_SIDECAR_PROBE_PATHS).split("\n")
    matched = sorted(n.split("\t")[0].rsplit(":", 1)[-1] for n in named if n)
    assert matched == sorted(_SIDECAR_IGNORE_RULES), (
        f"the sidecar paths do not resolve to the four shipped rules one-for-one: {named}")
    # `--no-index` is what makes this assertion able to fail, and it is the finding
    # this line carries. `git check-ignore` WITHOUT it never reports a path the
    # index already carries: `backlog/data/usage.db` is committed in this repo, so a
    # plain `check-ignore` exits 1 whatever `.gitignore` says and a global `*.db`
    # rule — the exact rule clause 2 forbids — would have left it green. Measured:
    # with `*.db` written to this repo's `.gitignore`, `check-ignore` still prints
    # nothing (exit 1) while `check-ignore --no-index -v` prints
    # `.gitignore:2:*.db<TAB>backlog/data/usage.db` and exits 0. `--no-index` applies
    # the rule set as if the path were untracked, which is the question actually in
    # interest: would the NEXT witness, not yet in the index, be skipped?
    # `test_a_global_db_ignore_rule_would_hide_the_witness_it_was_written_for` is
    # this assertion's control and runs the identical call under `*.db`.
    unindexed = _git(repo, "check-ignore", "--no-index", "-v",
                     f"{B.WITNESS_ARTIFACT_DIR}/usage.db")
    assert unindexed.stdout == "" and unindexed.returncode == 1, (
        "a rule in the shipped pair matches the witness database once the index "
        "exemption is lifted, so the next sweep's whole-tree `git add` would skip "
        f"archiving a fresh witness beside it: {unindexed.stdout!r}")

    # Step 3, the sweep runs again over a witness that has been opened since.
    (data / "usage.db-wal").write_bytes(b"\x75\x7a\x77\x01" + b"\x00" * 8188)
    (data / "usage.db-shm").write_bytes(b"\x00" * 32768)
    _git_ok(repo, "add", "-A")
    assert _git_ok(repo, "diff", "--cached", "--name-only") == "", (
        "the sweep staged something after #2960 landed: "
        + _git_ok(repo, "diff", "--cached", "--name-only"))
    assert _sidecars(_git_ok(repo, "ls-files").split()) == [], (
        "the sweep re-admitted a sidecar the rule was written to keep out")

    # Step 4, why the landing route deletes: once the rule exists, naming an
    # on-disk sidecar to `git add -A` is an error, and `land()` propagates it.
    refused = _git(repo, "add", "-A", "--", wal)
    assert refused.returncode != 0, (
        "an ignored-but-present sidecar was addable by path, so "
        "`automod_vault_land` could have taken an index-only untrack after all "
        "and this round's premise about the route is wrong: " + refused.stdout)

    # Step 5, control: take the rules out and the same sweep re-admits both.
    (repo / ".gitignore").write_text("", encoding="utf-8")
    dirty = _git_ok(repo, "status", "--porcelain")
    assert {line[3:] for line in dirty.split("\n") if line} >= {wal, shm}, (
        "positive control for the rule: with no ignore rule the sweep still left "
        f"both sidecars alone, so their absence above was never the rule's doing: "
        f"{dirty!r}")


def test_a_global_db_ignore_rule_would_hide_the_witness_it_was_written_for(tmp_path):
    """#2960 clause 2's `no global *.db rule`, paid for with the failure it prevents.

    The vault holds tracked witness databases, so a rule broad enough to be
    convenient is broad enough to make a witness invisible: `git add -A` skips an
    ignored path silently when it is sweeping a whole tree, and refuses it when
    asked by path — either way the archive never lands and nothing is red. This
    asks for the same new witness under both rule shapes and requires the shipped
    pair to admit it where `*.db` refuses.
    """
    repo = _witness_sweep_repo(tmp_path)
    data = repo / B.WITNESS_ARTIFACT_DIR
    new = f"{B.WITNESS_ARTIFACT_DIR}/2026-10-18.2960-lloyd-data-usage.db"
    (data / Path(new).name).write_bytes(b"SQLite format 3\x00" + b"\x00" * 201)

    (repo / ".gitignore").write_text("*.db\n", encoding="utf-8")
    broad = _git(repo, "add", "-A", "--", new)
    assert broad.returncode != 0 and new not in _git_ok(repo, "ls-files").split(), (
        "a global `*.db` rule admitted a fresh witness anyway, so the narrowness "
        f"this clause pins buys nothing: rc={broad.returncode}")

    (repo / ".gitignore").write_text("\n".join(_SIDECAR_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    _git_ok(repo, "add", "-A", "--", new)
    assert new in _git_ok(repo, "ls-files").split(), (
        "the shipped pair made a fresh witness unaddable, which is the failure the "
        "rule was supposed to avoid and the reason it is scoped to one directory "
        "and two suffixes")

    # Control for the `--no-index` probe in
    # `test_the_shipped_sidecar_rule_holds_a_removal_against_the_next_sweep`, and
    # the reason that probe is not a self-true assertion: the identical call under a
    # global `*.db` rule. The witness here is TRACKED, so a plain `check-ignore`
    # reports nothing and exits 1 either way; only `--no-index` shows the rule that
    # would hide the next witness. Without this half, an assertion that
    # `--no-index` is silent under the shipped pair would be indistinguishable from
    # an assertion that can never fire.
    (repo / ".gitignore").write_text("*.db\n", encoding="utf-8")
    broad = _git(repo, "check-ignore", "--no-index", "-v",
                 f"{B.WITNESS_ARTIFACT_DIR}/usage.db")
    assert broad.returncode == 0 and broad.stdout.strip(), (
        "`--no-index` stayed silent under a global `*.db` rule over a tracked "
        "witness, so the sibling node's silence under the shipped pair proves "
        f"nothing about the rule set: rc={broad.returncode} out={broad.stdout!r}")
    assert broad.stdout.split("\t")[0].endswith("*.db"), (
        f"`--no-index` named a rule other than the global one: {broad.stdout!r}")


def _live_vault() -> Path:
    """`~/obsidian` as a git tree, or a FAILURE — never a skip.

    Shared by the two nodes that read it. `tests/board_presence.py` gives the route
    (`LLOYD_OBSIDIAN_VAULT`, else `~/obsidian`) and the reason for failing on an
    absent corpus: an absent vault makes the only measurement of these clauses "not
    run", and a `skipped` line files a missing pin as nobody's problem.
    """
    import board_presence

    vault = board_presence.vault_root()
    if not (vault / ".git").exists():
        pytest.fail(
            f"{vault} is not a git vault, so #2960's vault clauses cannot be "
            "measured. Failing rather than skipping, the way board_presence.py "
            "fails on an absent board: the vault IS the corpus these clauses "
            "certify, and `skipped` would file the missing pin as nobody's "
            "problem. The vault half of #2960 is NOT pinned by this run.")
    return vault


def test_the_vault_index_carries_no_witness_sidecar_anymore():
    """#2960 clause 1 and 2's STRUCTURE, read off the live vault read-only.

    The vault half of #2960 is vault commit `da452331`, and a repo round cannot
    carry it: the two sidecars left the vault index and `.gitignore` gained the two
    shipped lines. Both are live facts about `~/obsidian`, and this node is the
    recurrence guard for them — the reason a later sweep that commits a `-wal`
    again goes red in a suite run rather than in someone reading
    `git log -- backlog/data/usage.db-wal`. It shells out to `git` with read-only
    subcommands only (`ls-files`, `check-ignore`, `rev-parse`): no `git status`, no
    `git add`, nothing that takes the vault's index lock while a job may be
    committing.

    WHY THIS NODE IS NOT MARKED `live_vault`, and the half that is. `pytest.ini`
    marks a node `live_vault` when "a file an hourly autoresearch promotion or a
    nightly job can rewrite between rounds" is what it asserts, because the gate
    runs `-m "not live_vault and not fault_injection"` and such a node would fail
    the next author for the previous writer's change. What is left here is the
    shape #2960 lands, and the ignore pair makes it self-enforcing: while those two
    lines stand, no whole-tree sweep CAN re-admit a `.db-wal`/`.db-shm`, so the only
    way this node goes red is the regression it exists to catch — someone removed
    the rules or tracked a sidecar again. The volatile half, the witness's own BYTES
    (blob `0c73fbd5`, 339,968 B, 3,787 rows), is a content claim about data a future
    item may legitimately re-publish, and it lives in
    `test_the_live_vault_witness_bytes_survive_their_own_verification_command`,
    marked. Both are read here rather than assumed, and the mechanism behind them is
    pinned hermetically in this file by
    `test_the_shipped_sidecar_rule_holds_a_removal_against_the_next_sweep` and
    `test_the_real_sweep_producer_cannot_re_admit_the_sidecars_it_committed_once`,
    which run under the gate's mark expression from a `tmp_path` tree.

    The vault is read the way `tests/board_presence.py` reads it
    (`LLOYD_OBSIDIAN_VAULT`, else `~/obsidian`) and its absence FAILS rather than
    skips, for the reason that file gives: an absent vault makes the only
    measurement of this clause "not run", and the clause is either pinned or it is
    not.
    """
    vault = _live_vault()

    tracked = _git_ok(vault, "ls-files").split()
    assert _sidecars(tracked) == [], (
        f"the vault tracks SQLite sidecars again: {_sidecars(tracked)} — the "
        "whole-tree pre-flight sweep re-commits them and any read-write open "
        "checkpoint moves the witness's own bytes (measured: md5 7521076b/4,096 B "
        "to de0fbd28/16,384 B, the 24,752-byte -wal consumed)")
    assert f"{B.WITNESS_ARTIFACT_DIR}/usage.db" in tracked, (
        "the pinned witness left the vault index; #2960 removes its sidecars and "
        "nothing else")
    witnesses = [p for p in tracked if re.search(r"\.(?:db|sqlite3?)$", p)]
    # A floor, not a membership re-assertion: `usage.db in witnesses` is already
    # implied by the line above, so what the probe below needs proving independently
    # is that the list is not empty — an empty `witnesses` would make `check-ignore`
    # over it silently empty and the clause unmeasured. 20 is well under the 28
    # tracked witness databases today (23 `.db` under `backlog/data`, 5 `.sqlite*`,
    # one of them `index.sqlite`), and #2960 adds none and removes none; a legitimate
    # re-publish only ever adds, so nothing above the floor can pin.
    assert len(witnesses) >= 20, (
        f"only {len(witnesses)} witness databases are tracked, so the probe below "
        "that no witness is ignorable is reading a near-empty list — check-ignore "
        "over zero paths exits 1 and prints nothing, which is what an unmeasured "
        "clause looks like from green")
    # `--no-index`, and for the same reason as the scratch-repo probe two nodes
    # above: every path in `witnesses` is in the index, so a plain `check-ignore`
    # over them reports nothing and exits 1 no matter what the vault's `.gitignore`
    # says — including a future `*.db` line, which is precisely the rule clause 2
    # forbids and the only thing this assertion is here to catch. `--no-index`
    # applies the rule set as if each path were untracked, so the assertion fires on
    # the rule and not on the index. Its control — the same call, non-empty under
    # `*.db` — is in `test_a_global_db_ignore_rule_would_hide_the_witness_it_was_written_for`.
    ignored = _git(vault, "check-ignore", "--no-index", "--stdin",
                   input="\n".join(witnesses))
    assert ignored.stdout == "", (
        f"a rule in the vault's .gitignore matches a tracked witness database once "
        "the index exemption is lifted, so the next sweep would skip archiving a "
        f"new witness beside it: {ignored.stdout!r}")

    rules = [ln.strip() for ln in (vault / ".gitignore").read_text(
        encoding="utf-8").split("\n") if ln.strip() and not ln.startswith("#")]
    for shipped in _SIDECAR_IGNORE_RULES:
        assert shipped in rules, (
            f"the vault's .gitignore no longer carries a shipped sidecar rule "
            f"(#2960's `.db` pair, #3230's `.sqlite*` pair): {shipped!r} missing "
            f"from {rules}")
    # The filter that picks which rules this loop inspects is itself spelling-sensitive,
    # and #2960's spelling (`*` -> `x`) is wrong in the way this item exists to catch:
    # `backlog/data/*.sqlite*-wal` becomes `backlog/data/*.sqlitex-wal`, where the `-wal`
    # is no longer preceded by `sqlite` but by `x`, so `_SIDECAR_RX` cannot match it and
    # the loop silently inspected 2 of the 4 shipped rules. Measured both ways:
    # `.replace("*", "x")` matches the `.db` pair only, `.replace("*", "")` matches all
    # four. Empty-deleting is the right normalisation because the property asked is
    # "does this rule name a sidecar suffix", and it keeps the `.db` pair matching while
    # adding a rule the loop previously never saw. The assertion below is what stops the
    # filter from going blind a second time: it fails the day a shipped rule is not in
    # the loop's own view, which is the only way anyone notices.
    inspected = [r for r in rules if _SIDECAR_RX.search(r.replace("*", ""))]
    assert set(_SIDECAR_IGNORE_RULES) <= set(inspected), (
        f"the scoping loop's own filter no longer sees every shipped rule, so an "
        f"unscoped twin of one could enter the vault unnoticed: shipped="
        f"{_SIDECAR_IGNORE_RULES} inspected={inspected}")
    for rule in inspected:
        assert rule.startswith(f"{B.WITNESS_ARTIFACT_DIR}/"), (
            f"an unscoped sidecar rule entered the vault's .gitignore, and the "
            f"vault holds witness stores outside {B.WITNESS_ARTIFACT_DIR}/: {rule!r}")

    # `git check-ignore -v` naming the shipped rule is the clause's own check, over one
    # path per rule, as a complement to the first assertion of this node
    # (`_sidecars(tracked) == []`), which is what actually catches a re-tracked path by
    # reading the index. It is not itself that catch, and the earlier version of this
    # comment claimed it was ("exits 1 when a path is tracked again, asserted here rather
    # than assumed") — it asserts no such thing. What the flag is for is measured in
    # `test_the_sqlite_sidecar_pair_holds_a_removal_against_the_next_sweep`, where a
    # sidecar really is tracked and the flag-less probe goes silent on it; this vault is
    # read-only, so the demonstration lives in the scratch tree and not here.
    #
    # The four-path equality is the point of the call: it closes only if each rule
    # resolves for a path of its own and no path resolves to two rules, which is what
    # makes the two `.sqlite*` lines #3230 adds actually checked rather than merely
    # present in the file. Measured on the live vault, `--no-index` and plain `-v` print
    # the same four rules today — no probe path is tracked since a2030eb1 unlinked the
    # `.sqlite` pair — so the flag costs nothing and buys the property that a future
    # re-tracking cannot silently drop a line from the output this equality reads.
    named = _git_ok(vault, "check-ignore", "--no-index", "-v",
                    *_SIDECAR_PROBE_PATHS).split("\n")
    matched = sorted(n.split("\t")[0].rsplit(":", 1)[-1] for n in named if n)
    assert matched == sorted(_SIDECAR_IGNORE_RULES), (
        f"the four sidecar paths do not resolve one-for-one to the four shipped rules: "
        f"{named}")

    # `test_the_vault_index_carries_no_witness_sidecar_anymore` stops here: every
    # assertion above is about the SHAPE #2960 landed, which the shipped pair keeps
    # true on its own. The witness's own bytes are the volatile half, and they moved
    # once before this item existed. They are pinned, marked, two nodes down.


@pytest.mark.live_vault
def test_the_live_vault_witness_bytes_survive_their_own_verification_command():
    """#2960's byte pin, marked `live_vault` because it is a CONTENT claim.

    The witness whose sidecars were untracked must still be the bytes the untracking
    left behind: blob `0c73fbd5` at 339,968 B — NOT the 233,472 B / blob `4dd64e71`
    that #1919's freeze message names, because the pre-flight commit `ab50e4bc` had
    already moved those bytes before this item was filed. `pytest.ini` excludes
    exactly this kind of node from the gate (`-m "not live_vault and not
    fault_injection"`): the bytes are live vault content that a future, legitimate
    re-publish of the witness moves on purpose, and a hard gate rung must not fail
    the next author for the previous writer's change. The shape that must NOT move —
    no sidecar in the index, the two rules standing, no rule touching a witness — is
    unmarked in the node above and runs at the gate, and the mechanism both rest on
    is pinned hermetically by the `tmp_path` nodes in this file. A deliberate
    re-publish moves the blob, the byte size and the row count together, and this
    node is where that re-publish has to be recorded.

    The last block is the item's own acceptance check, run as written: the command
    the convention emits, from the vault root, at the relative path the owed note
    carries, with the worktree hash taken before and after. That is the one place the
    whole claim — verifying the witness is no longer an act that rewrites it — is
    measurable against the real file. `hash-object` reads a file and hashes it; it
    takes no index lock, and the open it brackets creates only the sidecar pair the
    shipped rules already hide.
    """
    vault = _live_vault()
    blob = _git_ok(vault, "rev-parse", f"HEAD:{B.WITNESS_ARTIFACT_DIR}/usage.db").strip()
    size = int(_git_ok(vault, "cat-file", "-s", blob).strip())
    assert (blob, size) == ("0c73fbd542e699c56550161378e35fb27487b668", 339968), (
        f"the witness moved: blob {blob} at {size:,} B, pinned at "
        "`0c73fbd5`/339,968 B by vault commit da452331 (which removed its sidecars "
        "and nothing else)")

    before = _git_ok(vault, "hash-object", WITNESS_STORE).strip()
    opened = subprocess.run(B._rederive_command(WITNESS_STORE, "db"),
                            shell=True, capture_output=True, text=True, cwd=vault)
    assert opened.returncode == 0, (opened.stdout, opened.stderr)
    assert opened.stdout.split() == ["3787", str(size)], (
        f"the emitted command over the real witness printed {opened.stdout!r}, not "
        "the 3,787 rows and the byte size the item and #1918/#1919 quote — "
        "everything a reader is told to run is broken, not just this node")
    assert before == blob, (
        f"the witness in the working tree ({before}) is not the committed witness "
        f"({blob}); the end-to-end open below proves nothing about the tracked file")
    after = _git_ok(vault, "hash-object", WITNESS_STORE).strip()
    assert after == before, (
        f"the read-only open of the witness still rewrote it: hash {before} -> "
        f"{after} — which is the exact damage #2960 exists to stop")


#: The producer #2960's triage names for the re-committing: a nightly job's
#: pre-flight step is `scripts/util/vault-commit.sh` invoked with NO pathspec, and
#: line 299 of it is the whole-tree `git add -A` that put the pair into `c3a3f8fd`
#: and `8c56389f`. `VAULT_DIR` (line 129) is how a test points it at a scratch tree,
#: which is the route `tests/test_vault_commit_attribution.py` already uses.
VAULT_COMMIT_SH = (Path(__file__).resolve().parents[1]
                   / "scripts" / "util" / "vault-commit.sh")


def _real_pre_flight_sweep(repo: Path, *, sidecar_refusal: str = "on") -> subprocess.CompletedProcess:
    """Run the actual sweep producer over `repo`, the way a pre-flight step does:
    one argument, no ` -- <path>` tail, so the wrapper sweeps the whole tree. The
    env is the minimal one `test_vault_commit_attribution.py` uses for the same
    script — `VAULT_DIR` for the target, no HOME so no `~/.gitconfig` leaks an
    identity, and `LLOYD_PYTHON` naming this interpreter for the rungs the wrapper
    shells out to.

    `sidecar_refusal="off"` stands the #3236 suffix guard down for a CONTROL run
    that has to show the leak: those nodes delete the ignore lines and require the
    WAL+SHM to reach the commit, and the guard refuses the companion pair whatever
    the ignore file says, so routed through it they would refuse for the very reason
    the node exists to reproduce. The default is production behaviour, and every
    MAIN run in this file leaves it at the default.
    """
    assert VAULT_COMMIT_SH.exists(), f"the sweep producer moved: {VAULT_COMMIT_SH}"
    env = {"VAULT_DIR": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin",
           "LLOYD_PYTHON": sys.executable}
    if sidecar_refusal == "off":
        env["LLOYD_VAULT_SIDECAR_REFUSAL"] = "off"
    return subprocess.run(
        ["bash", str(VAULT_COMMIT_SH), "autonomy-data-pipeline: pre-flight 2026-10-18"],
        capture_output=True, text=True, timeout=240, cwd=str(repo), env=env)


def test_the_real_sweep_producer_cannot_re_admit_the_sidecars_it_committed_once(tmp_path):
    """#2960 clauses 1 and 2 measured across the seam they actually occur at.

    The scratch `git add -A` two nodes above is the operation but it is not the
    producer, and the review said so: the thing that committed the pair twice on
    2026-10-17 is `scripts/util/vault-commit.sh` with no pathspec, whose `git add -A`
    at line 299 sweeps whatever it finds and whose `unattributed dirty state:` block
    (line 383) is the string in both commit messages. That script ships in this repo,
    so the recurrence guard runs IT over the replayed vault state rather than a
    stand-in — `VAULT_DIR` pointed at the scratch tree, which is the established
    route for this wrapper.

    Sequence: the witness committed with its pair, then the shipped rules and the
    index removal, then SQLite puts both bytes back on disk (which is what any open
    does, `?mode=ro` included), then the real producer runs. Its commit must name
    neither sidecar, the index must still carry no sidecar, and the tree must be
    clean — a present-and-ignored file is precisely what the sweep used to eat.

    The control is the same producer over the same state with the two rule lines
    gone: it commits both sidecars, and it labels its own commit with the
    `unattributed dirty state:` block the vault's two commits carry. Without that
    half, "the producer named neither sidecar" would be indistinguishable from a
    producer that never commits anything.
    """
    repo = _witness_sweep_repo(tmp_path)
    data = repo / B.WITNESS_ARTIFACT_DIR
    wal, shm = f"{B.WITNESS_ARTIFACT_DIR}/usage.db-wal", f"{B.WITNESS_ARTIFACT_DIR}/usage.db-shm"
    # The wrapper commits under whatever identity git resolves, and the fixture env
    # carries no HOME, so the identity lives in the repo's own config — the way
    # `test_vault_commit_attribution.py`'s fixture sets it.
    _git_ok(repo, "config", "user.email", "autonomy-data-pipeline@lloyd.invalid")
    _git_ok(repo, "config", "user.name", "autonomy-data-pipeline")

    (repo / ".gitignore").write_text("\n".join(_SIDECAR_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    _git_ok(repo, "rm", "-q", "--cached", "--", wal, shm)
    _git_ok(repo, "add", "--", ".gitignore")
    _git_ok(repo, "commit", "-qm", "untrack the sidecars")
    # Prose the sweep has to carry, so its commit exists: with ONLY an ignored
    # sidecar on disk the wrapper exits at its porcelain check without committing,
    # and `git show HEAD` would then be read as "named no sidecar" whether the
    # producer ran or not. This file is what makes the assertion below a reading of
    # a real commit.
    (repo / "memory").mkdir(exist_ok=True)
    (repo / "memory" / "sweep-note.md").write_text("---\ntype: note\n---\n\n"
                                                   "a job's own write.\n",
                                                   encoding="utf-8")
    (data / "usage.db-wal").write_bytes(b"\x75\x7a\x77\x01" + b"\x00" * 8188)
    (data / "usage.db-shm").write_bytes(b"\x00" * 32768)

    swept = _real_pre_flight_sweep(repo)
    assert swept.returncode == 0, (
        "the real sweep producer exited nonzero, so everything below is a broken "
        f"harness rather than a verdict: {swept.stdout[-400:]} {swept.stderr[-400:]}")
    names = [ln for ln in _git_ok(repo, "show", "--format=", "--name-only",
                                  "HEAD").split("\n") if ln.strip()]
    assert "memory/sweep-note.md" in names, (
        "the sweep producer ran but committed no prose, so it never reached its "
        f"`git add -A` and the two assertions below read a stale HEAD: {names}")
    assert not _sidecars(names), (
        f"the sweep's own commit carries a sidecar again: {_sidecars(names)} — this "
        "is the shape of `c3a3f8fd`, the commit #2960 exists to make impossible")
    assert _sidecars(_git_ok(repo, "ls-files").split()) == [], (
        "the sweep re-admitted a sidecar into the index")
    assert _git_ok(repo, "status", "--porcelain") == "", (
        "the sweep left the tree dirty over a present-and-ignored sidecar, which is "
        "the cue every later sweep takes as work: "
        + _git_ok(repo, "status", "--porcelain"))

    # Control: without the two lines the same producer commits both sidecars, and
    # says it is carrying state it did not write.
    (repo / ".gitignore").write_text("", encoding="utf-8")
    (repo / "memory" / "sweep-note.md").write_text("---\ntype: note\n---\n\n"
                                                   "a job's own write, again.\n",
                                                   encoding="utf-8")
    (data / "usage.db-wal").write_bytes(b"\x75\x7a\x77\x01" + b"\x00" * 8188)
    (data / "usage.db-shm").write_bytes(b"\x00" * 32768)
    bare = _real_pre_flight_sweep(repo, sidecar_refusal="off")
    assert bare.returncode == 0, (bare.stdout[-400:], bare.stderr[-400:])
    control = [ln for ln in _git_ok(repo, "show", "--format=", "--name-only",
                                    "HEAD").split("\n") if ln.strip()]
    assert set(_sidecars(control)) == {wal, shm}, (
        "control: with no ignore rule the real producer still refused to commit the "
        f"sidecars, so the clean result above proves nothing about the rules: {control}")
    assert "unattributed dirty state" in _git_ok(repo, "log", "-1", "--format=%B"), (
        "the control commit does not carry the block that names the vault's two "
        "incidents, so this replay is not the incident's shape")


def test_no_format_the_convention_archives_is_handed_a_vacuous_proving(tmp_path):
    """#2267 clause 6 as amended for this round: no archived format gets a
    line-count-only demand.

    The original clause ordered a copy of
    `~/lloyd-data/logs/services/agent-llm-primary.log` into `backlog/data`, to be
    re-derived with the vacuous `wc -l` this item exists to retire. The review
    called that unsatisfiable twice — the log grows daily (3,138,311 bytes at
    triage, 6,179,560 at this round's probe, 6,244,939 at the review's own read),
    so no figure a clause names for it survives the round that carries it — and
    this round amended the clause to the property below (ratification is the next
    review's). Both halves of the retired demand are already refused by the
    generator itself: the bytes are over `WITNESS_MAX_BYTES`, and the command it
    would have carried is the one clause 4 removed. What is left to pin is the
    property one format cannot establish alone — that the fix reaches every
    extension the convention takes, not just the json triage happened to cite —
    because a `.jsonl` quoted from its line count and a `.parquet` whose real
    report command the item never quoted both pass on a table of one.

    So: every format in `WITNESS_EXTS` is asked through the real generator here. A
    file format's clause must carry `wc -l -c`, and must NOT carry the bare
    `wc -l < artifact`. The three store formats carry the command #2751 put in place
    of the `sqlite_master` count — total rows beside byte size, the same
    `_rederive_command` the generator itself calls — and NOT that retired count,
    which was constant across any two extracts of one schema and so pinned as little
    as the single-figure `wc -l` did. The old assertion here read `"sqlite_master" in
    clause`, which is the sentence #2751 clause 3 makes false; rewriting it is part of
    this change, not an accident of it.
    """
    d = tmp_path / "lloyd-data" / "_pipeline" / "reflection"
    d.mkdir(parents=True)
    for ext in sorted(set(B.WITNESS_EXTS)):
        witness = d / f"run.{ext}"
        witness.write_text('{"rows": 17}\n')
        assert B.in_git_tree(witness) is False, (ext, "fixture must be out of tree")
        out = B.add_witness_artifact_clause(_AUTHORED, _BODY_1869.format(witness=witness))
        assert len(out) == 2, (ext, out)
        artifact = f"{B.WITNESS_ARTIFACT_DIR}/run.{ext}"
        clause = out[1]
        if ext in B._SQL_WITNESS_EXTS:
            assert f"`{B._rederive_command(artifact, ext)}`" in clause, (
                f"a .{ext} witness whose clause carries something other than the "
                f"byte-varying store command: {clause}")
            assert "sqlite_master" not in clause, (
                f"a .{ext} clause back on the schema-count figure #2751 retired: "
                f"{clause}")
        else:
            assert f"`wc -l -c < {artifact}`" in clause, (ext, clause)
            assert f"`wc -l < {artifact}`" not in clause, (
                f"a .{ext} witness was handed the vacuous single-figure form: {clause}")


def test_a_clause_that_already_names_an_archive_adds_no_second_one(tmp_path):
    """The de-dup half of the trigger: the rule is one clause per item, and an
    item whose contract already routes the bytes (the `backlog/data/`
    convention, or an explicit vault path) is done asking."""
    witness = _witness(tmp_path)
    body = _BODY_1869.format(witness=witness)
    for clause in (f"commit the extract to `backlog/data/{witness.name}` in the vault",
                   "the mirror at `~/obsidian/knowledge/inner-voice/iv-metrics.jsonl` "
                   "carries the same bytes"):
        out = B.add_witness_artifact_clause([_AUTHORED[0], clause], body)
        assert out == [_AUTHORED[0], clause], out


def test_a_confirmed_verdict_leaves_the_graded_contract_exactly_as_authored(
        tmp_path, isolated):
    """#2289 clause 1: the contract a code round is refused on cannot be one that
    orders a vault commit.

    End to end through the real writer — `record_verdict(confirmed)` on a real item
    in an isolated backlog dir, read back off disk the way `acceptance_clauses_of`
    reads it — a body naming a witness inside no git tree leaves the item's graded
    `acceptance_clauses` exactly as authored: same count, same order, and no "witness
    bytes have no history" demand anywhere in it. The verdict itself is still
    recorded, which is the half that stops this from being a fix that quietly stops
    triaging: the `## Automod triage` section and its `**Verdict:** confirmed` line
    have to survive the routing.

    What it retires: #2283's round SM_20261006_102005 was refused twice on a clause 6
    demanding that item's quoted promotions ledger be archived into the vault, and a
    code diff cannot contain the vault (`vault_round.py:1161`) — the only route to that
    commit is `automod_vault_land`, the rail #2283 exists to repair. The node this
    replaces, `test_the_generated_clause_reaches_the_graded_contract`, pinned the old
    destination on purpose (it was checking the wording survived the post-landing
    backstop), so rewriting it is part of the change, not an accident of it.
    """
    witness = _witness(tmp_path)
    assert B.in_git_tree(witness) is False, "fixture must sit outside every tree"
    authored = ["the printed count is pinned by a test — tests/test_x.py",
                "the null row still renders as it did — tests/test_y.py"]
    p = write_item(isolated, 11, body=_BODY_1869.format(witness=witness))

    B.record_verdict(B.item_by_id(11), "confirmed", "the counts re-measure exactly",
                     acceptance="the report re-derives from committed bytes",
                     acceptance_clauses=list(authored))

    graded = list(_fm(p).get("acceptance_clauses") or [])
    assert graded == authored, (
        "the graded contract is what triage authored, same count and same order, "
        f"with nothing generated appended: {graded}")
    assert not any("witness bytes have no history" in c for c in graded), graded
    text = p.read_text()
    assert "## Automod triage" in text and "**Verdict:** confirmed" in text, (
        "the triage verdict is still recorded on the item — moving where the witness "
        "demand goes is not the same as not triaging the item")


def test_the_witness_demand_reaches_the_owed_list_verbatim_with_its_command(
        tmp_path, isolated):
    """#2289 clause 2: owed rather than graded — and executable by a fresh session.

    Same real writer, same isolated dir. `human_clauses` gains the generated demand
    verbatim — compared against the generator's own output, so the routing cannot
    quietly re-word it — still naming the three things whoever lands it needs with no
    other context: the source path the bytes came from, the vault target
    `backlog/data/<name>`, and the one re-derive command `wc -l -c < backlog/data/
    <name>`. The item's prose is checked too: an owed entry that lives only in front
    matter is one the next reader of the item never sees, and the whole convention of
    135 delivered witnesses in `backlog/data/` arrived through this route.

    The distinction the item turns on is pinned last: `split_post_landing_clauses`
    leaves this clause where it is, so its being owed is the rule's doing and not the
    post-landing backstop having moved a time-shaped clause. If the demand ever grows
    a phrase like "after the next sweep", that backstop moves it for the wrong reason
    and the two answers stop being distinguishable.
    """
    witness = _witness(tmp_path)
    body = _BODY_1869.format(witness=witness)
    p = write_item(isolated, 12, body=body)

    B.record_verdict(B.item_by_id(12), "confirmed", "the counts re-measure exactly",
                     acceptance="the report re-derives from committed bytes",
                     acceptance_clauses=list(_AUTHORED))

    fm = _fm(p)
    owed = list(fm.get("human_clauses") or [])
    expected = B.add_witness_artifact_clause(list(_AUTHORED), body)[1]
    assert owed and owed[-1] == expected, (
        f"the owed entry is the generated clause verbatim, not a paraphrase: {owed}")
    assert str(witness) in owed[-1], "the source path the bytes came from"
    assert "backlog/data/iv-metrics.jsonl" in owed[-1], "where they go in the vault"
    assert "wc -l -c < backlog/data/iv-metrics.jsonl" in owed[-1], (
        "and the one command that proves the copy")
    assert B.split_post_landing_clauses([owed[-1]])[1] == [], (
        "the owed placement is the rule's doing, not the backstop moving a "
        "time-shaped clause out of the graded list")
    assert "Owed after landing" in p.read_text(), (
        "the demand is in the item's prose as well as its front matter, or the item "
        "is not a handoff a fresh session can execute alone")


def test_witness_bytes_already_inside_a_git_tree_add_nothing_to_either_list(
        tmp_path, isolated):
    """#2289 clause 3: moving the destination must not widen when the rule fires.

    Bytes already under history are not a missing witness at all, so neither the
    graded contract nor the owed list may gain a clause. This matters more than it
    sounds for a change whose entire effect is a destination: written as "append
    something to `human_clauses` whenever a witness is named", every item citing
    tracked evidence would acquire a copy-demand whose bytes are already committed —
    the same class of phantom obligation this item retires, parked one list over
    where nobody grades it and nobody closes it either.

    The witness is committed inside a real `git init` repository (`_git_commit` runs
    `git add` and `git commit`, and `git ls-files` is asserted), named by its
    absolute path, so the shipped probe is what answers "in a tree" — no stub stands
    in for the predicate this depends on.
    """
    repo = _git_repo(tmp_path)
    _git_commit(repo, "data/report.jsonl")
    tracked = repo / "data" / "report.jsonl"
    assert B.in_git_tree(tracked) is True, "the probe must say in-tree"
    assert _is_tracked(repo, "data/report.jsonl"), (
        "and the copy is under history, not merely written into a directory that "
        "happens to be a repository")
    body = (f"The sweep over `{tracked}` printed 17 rows, 9 of them null. "
            "The change is display-only.")
    p = write_item(isolated, 13, body=body)

    B.record_verdict(B.item_by_id(13), "confirmed", "the rows re-measure exactly",
                     acceptance="the report re-derives from committed bytes",
                     acceptance_clauses=list(_AUTHORED))

    fm = _fm(p)
    assert list(fm.get("acceptance_clauses") or []) == list(_AUTHORED), fm
    assert list(fm.get("human_clauses") or []) == [], (
        "tracked bytes are owed no copy: the owed list stays exactly as authored, "
        f"got {fm.get('human_clauses')}")

    # Positive control, and it is the load-bearing half of this node. A byte-for-byte
    # copy of those same rows in a directory no repository covers, named by the same
    # sentence shape, run through the same writer: it owes exactly one demand. Without
    # it the two assertions above would pass on a generator that had stopped firing
    # altogether — which, for a change whose entire effect is to move one destination,
    # is precisely the failure that would look like success.
    elsewhere = tmp_path / "lloyd-data" / "_pipeline" / "report.jsonl"
    elsewhere.parent.mkdir(parents=True, exist_ok=True)
    elsewhere.write_text(tracked.read_text())
    assert B.in_git_tree(elsewhere) is False, "the control file must be out of tree"
    p2 = write_item(isolated, 14, body=f"The sweep over `{elsewhere}` printed 17 "
                                       "rows, 9 of them null.")
    B.record_verdict(B.item_by_id(14), "confirmed", "the same rows, out of tree",
                     acceptance="the report re-derives from committed bytes",
                     acceptance_clauses=list(_AUTHORED))
    fm2 = _fm(p2)
    assert list(fm2.get("acceptance_clauses") or []) == list(_AUTHORED), fm2
    owed2 = list(fm2.get("human_clauses") or [])
    assert len(owed2) == 1 and "backlog/data/report.jsonl" in owed2[0], owed2


# ── #1889: only bytes that are on this disk can be a witness ─────────────────
#
# The rule above fires on a path an item NAMES, and until #1889 it accepted any
# token whose last segment looked absolute: the pattern made the `~`/`$HOME`
# prefix optional while the `/` was mandatory, so the tail of ANY relative path
# ending in a witness extension matched as a root-form one. #1886's body names
# the relative `chrome-extension/manifest.json`, the pattern returned
# `/manifest.json`, `in_git_tree` walked a nonexistent path up to `/` (where
# `git rev-parse --show-toplevel` exits 128) and reported "no history", and the
# emitter asked a round to `copy /manifest.json` — bytes that never existed on
# any machine, in a contract no vault-surface round can amend. So the two halves
# below are separate fixes: a token must be a real root-form path (clause 1),
# and a real root-form token must still be on the disk to count (clause 3).
# Together they leave the five legitimate clauses on the board — #1878, #1879,
# #1880, #1883 and #1884, whose witnesses all exist — firing exactly as before.

#: #1886's own body line 102, verbatim enough to reproduce the misparse. Its
#: only witness-extension path is the RELATIVE `chrome-extension/manifest.json`.
_BODY_RELATIVE_ONLY = (
    "**Same defect class, in code comments nobody is currently tracking:** "
    "`agent-services/guardian/datawatch.py:153` lists `web/.vite` among "
    "directories that \"merely hold a build or test cache\" on this tree, and "
    "`chrome-extension/manifest.json` is gitignored while its build output is "
    "tracked, so a fresh clone ships an unloadable extension.")

#: The three spellings a real out-of-tree store appears in, quoted from the
#: live items that fired the rule legitimately: #1879/#1880 name the first, #1884
#: the second, and #1883's `~/.local/state/lloyd-automod/...` store takes the
#: third form once `~` is resolved. All three must keep matching.
_OUT_OF_TREE_SPELLINGS = ("~/.local/state/lloyd-request-manifests/manifests/2026-09-30.ndjson",
                          "$HOME/lloyd-data-cutover-20260922-201723.log",
                          "/home/alansrobotlab/.local/state/lloyd-automod/promotions.jsonl")

_COPY_SRC_RX = re.compile(r"copy `([^`]+)` to `")


def _resolve(tok: str) -> Path:
    """`tok` as a file on this box: `$HOME` and `~` both stand for home.

    Spelled out here rather than calling the emitter's own resolver, so clause
    4's assertion is an independent reading of the emitted text.
    """
    return Path(os.path.expandvars(str(tok))).expanduser()


def test_a_relative_path_tail_yields_no_token_and_no_clause(tmp_path, monkeypatch):
    """#1889 clause 1: prose whose only witness-extension path is the relative
    `chrome-extension/manifest.json` yields no token from WITNESS_PATH_RX, and
    add_witness_artifact_clause returns the input clause list unchanged.

    Three readings of the same anchor. The positive control is the identical
    file name in its root form: an empty token list is the anchor refusing a
    relative tail, not a pattern that has stopped seeing `.json` at all. Then a
    mixed body — a real witness and the relative path in one paragraph — where
    the relative tail must contribute nothing even when a clause IS emitted, so
    the anchor is shown to hold next to a firing case rather than only in
    isolation. A URL's path is the second shape the old pattern could cut a
    token out of (`https://docs.example.com/run/report.jsonl`), and it is
    refused by the same boundary.
    """
    assert B.WITNESS_PATH_RX.findall(_BODY_RELATIVE_ONLY) == [], (
        f"a relative path's tail must not match as absolute: "
        f"{B.WITNESS_PATH_RX.findall(_BODY_RELATIVE_ONLY)}")
    assert B.WITNESS_PATH_RX.findall("`/chrome-extension/manifest.json`") == [
        "/chrome-extension/manifest.json"], "positive control: the root form matches"
    assert B.WITNESS_PATH_RX.findall(
        "Upstream `https://docs.example.com/run/report.jsonl` printed 17 rows.") == [], (
        "a URL's path is not a local witness either")

    out = B.add_witness_artifact_clause(_AUTHORED, _BODY_RELATIVE_ONLY)
    assert out == _AUTHORED, out
    assert not any("backlog/data/" in c for c in out), out

    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    (tmp_path / "h" / ".local").mkdir(parents=True)
    real = tmp_path / "h" / ".local" / "run.jsonl"
    real.write_text("{}\n" * 17)
    mixed = (_BODY_RELATIVE_ONLY + f" The live run over `{real}` printed 17 rows.")
    assert B.WITNESS_PATH_RX.findall(mixed) == [str(real)], (
        f"only the root-form path may be a token: {B.WITNESS_PATH_RX.findall(mixed)}")
    fired = B.add_witness_artifact_clause(_AUTHORED, mixed)
    assert len(fired) == 2, fired
    assert str(real) in fired[1] and "manifest.json" not in fired[1], fired[1]


def test_the_three_root_spellings_of_a_store_still_match_and_still_fire(tmp_path,
                                                                       monkeypatch):
    """#1889 clause 2: the anchor must not cost the rule its real reach.

    First half is the pattern over the three spellings the live items use, each
    matched IN FULL (the whole string, not a tail of it). Second half is the
    emitter over a body naming a store that really is out of tree in each of
    those shapes — one clause added in every case, and the clause names the
    spelling the body used.
    """
    for tok in _OUT_OF_TREE_SPELLINGS:
        assert B.WITNESS_PATH_RX.fullmatch(tok) is not None, f"{tok} must match whole"
        found = B.WITNESS_PATH_RX.findall(f"Live run over `{tok}` printed 17 rows.")
        assert found == [tok], f"{tok} must match in full, got {found}"

    def _fake_home(name: str) -> Path:
        home = tmp_path / name
        (home / ".local" / "state" / "req").mkdir(parents=True)
        return home

    fake = _fake_home("h1")
    (fake / ".local" / "state" / "req" / "m.ndjson").write_text("{}\n" * 17)
    monkeypatch.setenv("HOME", str(fake))
    tilde = B.add_witness_artifact_clause(
        _AUTHORED, "Over `~/.local/state/req/m.ndjson`: 17 rows.")
    assert len(tilde) == 2, tilde
    assert "~/.local/state/req/m.ndjson" in tilde[1], tilde[1]

    (fake / "cutover.log").write_text("cutover\n" * 4)
    dollar = B.add_witness_artifact_clause(
        _AUTHORED, "Over `$HOME/cutover.log`: 4 rows.")
    assert len(dollar) == 2, dollar
    assert "$HOME/cutover.log" in dollar[1], dollar[1]

    root_form = _witness(tmp_path, "usage.jsonl")
    absolute = B.add_witness_artifact_clause(
        _AUTHORED, f"Over `{root_form}`: 17 rows.")
    assert len(absolute) == 2, absolute
    assert str(root_form) in absolute[1], absolute[1]


def test_a_named_path_that_is_not_on_this_disk_gates_before_the_probe(tmp_path,
                                                                     monkeypatch):
    """#1889 clause 3: a `~`- or root-form path that does not exist on disk
    fires no clause, because the emitter checks existence before treating
    `probe() == False` as "no history", and the clause list comes back unchanged
    when that nonexistent path is the only candidate.

    Every probe here says "no git tree" — the answer that fired the rule for
    #1886, whose token was `/manifest.json` (quoted in the shape assertion, which
    asks only whether the pattern sees the shape; nothing here depends on what
    the filesystem root of the machine running this suite happens to hold). The
    three misses are built under `tmp_path`, one in each home spelling, so the
    only thing that can stop a clause is the stat, and the control under them is
    the same token with bytes written: that fires, on the probe that still says
    False.
    """
    empty = tmp_path / "empty-home"
    monkeypatch.setenv("HOME", str(empty))
    missing = ["~/lloyd-data/_pipeline/reflection/no-such-store.jsonl",
               "$HOME/nowhere/1999-01-01.ndjson",
               str(tmp_path / "gone" / "report.jsonl")]
    for tok in missing:
        assert B.WITNESS_PATH_RX.findall(f"`{tok}`") == [tok], (
            f"{tok} is still a token by shape; the gate must be existence")
        assert _resolve(tok).is_file() is False, f"fixture: {tok} must not exist"
        out = B.add_witness_artifact_clause(
            _AUTHORED, f"Live run over `{tok}` printed 17 rows.",
            probe=lambda path: False)
        assert out == _AUTHORED, f"a nonexistent witness fired: {out}"
    assert B.WITNESS_PATH_RX.findall("`/manifest.json`") == ["/manifest.json"], (
    "the shape #1886 was handed is still a shape the pattern sees")

    # And the same body with the bytes present does fire, so the list coming
    # back unchanged above is the stat and nothing else.
    (empty / "lloyd-data" / "_pipeline" / "reflection").mkdir(parents=True)
    (empty / "lloyd-data" / "_pipeline" / "reflection" / "no-such-store.jsonl").write_text(
        "{}\n" * 17)
    fired = B.add_witness_artifact_clause(
        _AUTHORED,
        "Live run over `~/lloyd-data/_pipeline/reflection/no-such-store.jsonl` "
        "printed 17 rows.", probe=lambda path: False)
    assert len(fired) == 2, fired


def test_every_clause_the_emitter_adds_names_bytes_that_exist(tmp_path, monkeypatch):
    """#1889 clause 4: for every clause the emitter does append, the path in its
    `copy `X`` resolves through expanduser() to an existing file.

    Two readings, because the property is about the CLAUSE, not only the trigger.
    First the three spellings, with the clause count asserted before the loop — a
    loop over zero emitted clauses would satisfy the property vacuously, which is
    how a rule that never fires looks identical to a rule that is checked. Then a
    body holding three candidate tokens — a nonexistent root form first in
    reading order, a real witness second, and the relative tail — where exactly
    one clause may exist, carrying exactly one `copy ` source (counted, not
    searched), and that source is the surviving token: no skipped candidate may
    leave its name in the artifact path or the prose. That is what pins the
    general guarantee rather than the three cases, since the clause is built from
    the one token the stat passed and nothing else can reach the text.
    """
    fake = tmp_path / "h"
    (fake / ".local" / "state").mkdir(parents=True)
    (fake / ".local" / "state" / "voice.log").write_text("line\n" * 3)
    (fake / "gate.json").write_text('{"rungs": 6}\n')
    monkeypatch.setenv("HOME", str(fake))
    bodies = ["Over `~/.local/state/voice.log`: 3 lines.",
              "Over `$HOME/gate.json`: 1 object.",
              f"Over `{fake / '.local' / 'state' / 'voice.log'}`: 3 lines."]
    n = 0
    for body in bodies:
        out = B.add_witness_artifact_clause(_AUTHORED, body)
        assert len(out) == 2, f"expected one emitted clause for {body!r}: {out}"
        for clause in out[len(_AUTHORED):]:
            src = _COPY_SRC_RX.search(clause)
            assert src, f"the clause no longer names its source: {clause}"
            assert _resolve(src.group(1)).is_file(), (
                f"clause orders bytes that do not exist: {src.group(1)!r} -> {clause}")
            n += 1
    assert n == 3, f"three clauses expected, checked {n}"

    loser = "~/nowhere-dir/dead-store.jsonl"
    winner = fake / ".local" / "state" / "live-store.jsonl"
    winner.write_text("{}\n" * 17)
    three = (f"Live run over `{loser}` printed nothing, "
             f"the real figures came from `{winner}`, "
             "and `chrome-extension/manifest.json` is unrelated.")
    assert B.WITNESS_PATH_RX.findall(three) == [loser, str(winner)], (
        f"fixture: two root-form tokens expected, "
        f"got {B.WITNESS_PATH_RX.findall(three)}")
    out = B.add_witness_artifact_clause(_AUTHORED, three)
    assert len(out) == 2, out
    added = out[len(_AUTHORED):]
    assert len(added) == 1, added
    clause = added[0]
    assert clause.count("copy `") == 1, f"one source expected in: {clause}"
    src = _COPY_SRC_RX.search(clause)
    assert src and src.group(1) == str(winner), f"{clause}"
    assert _resolve(src.group(1)).is_file(), clause
    for absent in ("dead-store", "manifest.json"):
        assert absent not in clause, f"a skipped candidate leaked into {clause}"


@pytest.mark.live_vault
def test_item_1886_contract_keeps_only_its_three_authored_clauses():
    """#1889 clause 5: the contract the mechanism corrupted is whole again.

    Reads the live vault (#1886's own item file), which no round under test
    controls — hence `live_vault`, the same mark `test_bench_audit_tasks.py`
    carries; the gate's `tests` rung deselects it (`TESTS_MARK_EXPR`), so the
    run cited for this clause is the one this round ran by hand. Its two halves:
    `acceptance_clauses` holds the three authored skill clauses with no witness
    clause among them and no `copy `/manifest.json`` line left in the prose, and
    re-running the emitter over that body now adds nothing — the proof that
    deleting the clause is not undone by the next triage of the same item.
    """
    p = sorted((Path.home() / "obsidian" / "backlog").glob("1886-*.md"))
    assert len(p) == 1, p
    text = p[0].read_text()
    fm, body = B._split_frontmatter(text)

    graded = fm["acceptance_clauses"]
    assert len(graded) == 3, graded
    assert not any("witness bytes have no history" in c for c in graded), graded
    assert not any("/manifest.json" in c for c in graded), graded
    assert "copy `/manifest.json`" not in body, body[body.find("Acceptance clauses"):]
    assert B.WITNESS_PATH_RX.findall(body) == [] or all(
        _resolve(t).is_file() for t in set(B.WITNESS_PATH_RX.findall(body))), (
        "any root-form token left in the body must at least be real bytes")
    assert B.add_witness_artifact_clause(list(graded), body) == list(graded), (
        "the emitter must not re-add a witness clause to #1886")


def test_the_docstring_carries_no_dated_ledger_count_about_the_vault_route():
    """#1987: the vault refusal row now writes per-clause verdicts, so the sentence
    saying it writes none — and its "(0 of 291 on 2026-09-30)" — had rotted."""
    doc = " ".join(B.add_witness_artifact_clause.__doc__.split())
    assert "0 of " + "291" not in doc
    assert "no per-clause verdicts" not in doc
    assert "VAULT_NO_AMENDMENT_ROUTE" in doc


# ── #2382: an over-bound witness is owed an extract, not silence ───────────────
#
# #2267 clause 3 bounded the demand, #2289 moved it to the owed list, and the
# over-bound token itself stayed a bare `continue` — the ruling that such a witness
# is served by an EXTRACT under the bound (owed #2 on #2267) was never said to
# anyone, while 492 items under `~/obsidian/backlog/*.md` cited an over-bound token
# (re-measured at triage, 2026-10-07; the largest were `~/.cache/qmd/index.sqlite`
# at 652,136,448 B and a 387,677,342 B request-manifest ndjson). The five clauses of
# #2382 are pinned here and in `test_clause_budget.py`: one note, its wording, its
# one-per-item shape, its owed-only destination, and the cap that gates it.

#: The substring that tells the two owed demands apart: only the over-bound note
#: states a ceiling, so a node can assert "no size note" without asserting the
#: absence of the copy demand the same call may legitimately owe.
_SIZE_NOTE_MARK = "byte ceiling"


def _over_bound(tmp_path: Path, name: str = "promotions.jsonl",
                sub: str = "lloyd-automod") -> Path:
    """A real store whose bytes are over `WITNESS_MAX_BYTES`, on disk, in no tree.

    The shape the item names is `~/.local/state/lloyd-automod/promotions.jsonl` at
    30,785,438 bytes against the 1 MiB bound; this is the same relation to the bound
    at a size a test may write, in a fresh subdirectory so several stores coexist.
    """
    d = tmp_path / "state" / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(b'{"row": 1}\n' * (B.WITNESS_MAX_BYTES // 10 + 1))
    assert p.stat().st_size > B.WITNESS_MAX_BYTES, "the fixture is over the bound"
    assert B.in_git_tree(p) is False, f"and outside every tree: {p}"
    return p


def test_an_over_bound_witness_publishes_one_owed_note_and_no_clause(tmp_path):
    """#2382 clause 1: the skip stops being silent, and the graded list is untouched.

    `route_to_owed=True` over text citing one on-disk over-bound token: the owed list
    gains ONE note naming that source path and the extract recipe, and the clause
    list comes back byte-for-byte as it came in. Neither destination may hold a
    demand for the store's whole bytes — that is the half #2267 clause 3 exists for,
    and it is why this is a different note rather than the same clause with a warning
    bolted on.

    What separates this from the node above it: `test_a_witness_beyond_the_size_bound_is_skipped_like_an_absent_one`
    pins the graded list at the DEFAULT route, where there is no owed destination and
    so nothing can be said at all. Only this route can carry the ruling, which is why
    the sentence that used to promise silence lived in the same file as a route that
    could not keep it.
    """
    witness = _over_bound(tmp_path)
    body = _BODY_1869.format(witness=witness)
    before = list(_AUTHORED)

    clauses, owed = B.add_witness_artifact_clause(list(_AUTHORED), body,
                                                  route_to_owed=True)

    assert clauses == before, f"the graded list is unchanged, clause for clause: {clauses}"
    assert _AUTHORED == before, "the caller's list object is never mutated in place"
    assert len(owed) == 1, f"exactly one note, got {owed}"
    note = owed[0]
    assert str(witness) in note, f"the note names the source path it is about: {note}"
    assert "extract" in note.lower(), f"the recipe is an extract: {note}"
    assert _SIZE_NOTE_MARK in note, note
    assert not any("witness bytes have no history" in c for c in clauses), clauses
    assert f"copy `{witness}`" not in note, (
        f"no demand for the store's whole bytes reaches either destination: {note}")


def test_the_over_bound_note_states_the_ceiling_the_subset_and_the_fallback(tmp_path):
    """#2382 clause 2: enough in the note to do the work without opening the source.

    A fresh session reads the owed entry off the item and has to know three things
    with no other context: the ceiling, numerically and by constant name, on what may
    be demanded; which subset of the store to publish, and the one command that
    proves it reproduces the figure the item quotes; and what to do when the figure
    cannot be reproduced under the bound — say so, do not order the store anyway.

    The length assertion is part of the clause, not decoration: `clean_clauses`
    truncates every entry at `CLAUSE_MAX_CHARS`, so a note longer than the ceiling it
    is quoting would arrive at the item cut off mid-sentence — with the fallback
    instruction, the last sentence, gone.

    The store is named `sessions.jsonl` rather than after the promotions mirror this
    rule first fired on, because #2560 made that basename a name the emitter will never
    offer bare — it is a retired vault slot, and a demand against it now names a dated
    sibling (#2513's node already sidesteps the same fact for the same reason). What is
    under test here is the note's three halves and its budget, which hold for any free
    name; the retired-name branch is pinned by `test_a_retired_witness_name_is_never_
    offered_as_free` and its two companions below.
    """
    witness = _over_bound(tmp_path, name="sessions.jsonl")
    body = _BODY_1869.format(witness=witness)
    _, owed = B.add_witness_artifact_clause(list(_AUTHORED), body, route_to_owed=True)
    assert len(owed) == 1, owed
    note = owed[0]

    limit = f"{B.WITNESS_MAX_BYTES:,}"
    assert B.WITNESS_MAX_BYTES == 1_048_576, "the bound is a named constant"
    assert limit == "1,048,576", limit
    assert "WITNESS_MAX_BYTES" in note, f"the ceiling by name: {note}"
    assert limit in note, f"the ceiling as a number a reader can compare against: {note}"

    artifact = f"{B.WITNESS_ARTIFACT_DIR}/{witness.name}"
    assert artifact in note, f"where the subset goes: {note}"
    assert f"`{B._rederive_command(artifact, 'jsonl')}`" in note, (
        f"the command that reproduces the quoted figure from the committed subset "
        f"(the same byte-varying one the clause carries): {note}")
    assert ("if the figure cannot be reproduced under it, say so rather than "
            "ordering the store") in note, f"the fallback, as an instruction: {note}"
    assert len(note) <= B.CLAUSE_MAX_CHARS, (
        f"the note must survive `clean_clauses` whole, or the fallback is the part "
        f"that gets truncated: {len(note)} > {B.CLAUSE_MAX_CHARS}")

    # And over the two shapes that spend the most characters: a long corpus-shaped
    # absolute path (the builder never stats, so real names can be asked for
    # directly), and a store, whose deriving command is a sqlite one-liner rather than
    # a `wc`. `clean_clauses` cuts an entry at `CLAUSE_MAX_CHARS` from the END, so the
    # first casualty of a long path is the fallback — the one sentence that stops a
    # round ordering the store anyway. The builder answers with a shorter wording when
    # the roomy one will not fit, and the mandatory halves have to survive the swap:
    # the source path, the ceiling by constant and by number, an extract, the command,
    # and the fallback last.
    for worst in ("~/.local/state/lloyd-request-manifests/manifests/"
                  "2026-09-30-deeply-nested-request-manifest-export.ndjson",
                  "~/lloyd-data/_pipeline/reflection/"
                  "a-quite-long-live-store-name-that-keeps-going.sqlite"):
        long_note = B._over_bound_extract_demand(worst)
        assert len(long_note) <= B.CLAUSE_MAX_CHARS, (
            f"{len(long_note)} chars over {B.CLAUSE_MAX_CHARS} for {worst}: "
            f"{long_note}")
        assert long_note.rstrip(".").endswith("rather than ordering the store"), (
            f"cut before the fallback could be read: {long_note}")
        assert worst in long_note, long_note
        assert "WITNESS_MAX_BYTES" in long_note and limit in long_note, long_note
        assert "extract" in long_note.lower(), long_note
        assert f"{B.WITNESS_ARTIFACT_DIR}/{Path(worst).name}" in long_note, (
            f"the artifact the subset goes to is still named, inside the command: "
            f"{long_note}")

    # The roomy wording is not retired, only bought when the budget allows: a normal
    # path still spells out where the extract is committed to.
    assert ("committed to `backlog/data/index.sqlite`"
            in B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")), (
        "a short path lost its roomy wording")

    # The store shape gets the store's command: the corpus's largest cited token is
    # a sqlite file, and `wc -l -c` over a db reproduces nothing.
    db = _over_bound(tmp_path, "index.db", "qmd")
    _, owed_db = B.add_witness_artifact_clause(
        list(_AUTHORED), _BODY_1869.format(witness=db), route_to_owed=True)
    assert len(owed_db) == 1, owed_db
    assert B._rederive_command("backlog/data/index.db", "db") in owed_db[0], owed_db[0]
    assert "backlog/data/index.db" in owed_db[0], owed_db[0]


def test_three_over_bound_tokens_yield_one_note_for_the_first_and_reach_only_owed(
        tmp_path, isolated):
    """#2382 clause 3: one note per item, first in reading order, owed only.

    Three distinct over-bound stores in one body, and the generator owes ONE note —
    an item is not asked for three extracts by one triage stamp — naming the first of
    them as the body reads them. Then the same body through the real writer: the note
    appears under `human_clauses` and never in `acceptance_clauses`, which is the
    destination #2289 settled and the reason this demand can never be what a code
    round is refused on.

    The verbatim comparison is against the generator's own output rather than a
    re-wording, so the routing cannot quietly paraphrase the ceiling or drop the
    fallback on the way into the front matter. It is generated with the SAME item id the
    writer will have in hand: since #2513 the dated artifact name carries the item id,
    and since #2560 the retired name at the head of this body always takes that branch,
    so a comparison built without one would be comparing a note for no item against a
    note for item 31 and calling the difference a paraphrase.
    """
    first = _over_bound(tmp_path, "promotions.jsonl", "lloyd-automod")
    second = _over_bound(tmp_path, "2026-09-30.ndjson", "manifests")
    third = _over_bound(tmp_path, "index.db", "qmd")
    body = (f"Row counts came from `{first}`, cross-checked against `{second}` and "
            f"again against `{third}`; `miss_rate` was null in 9.")
    tokens = B.WITNESS_PATH_RX.findall(body)
    assert tokens == [str(first), str(second), str(third)], (
        f"the body really cites three, in this order: {tokens}")

    clauses, owed = B.add_witness_artifact_clause(list(_AUTHORED), body,
                                                  route_to_owed=True, item_id=31)
    assert clauses == list(_AUTHORED), clauses
    assert len(owed) == 1, f"three over-bound tokens, one note: {owed}"
    assert str(first) in owed[0], f"the first in reading order: {owed[0]}"
    assert ".31-" in owed[0], f"the artifact is the item's own dated sibling: {owed[0]}"
    assert str(second) not in owed[0] and str(third) not in owed[0], owed[0]

    p = write_item(isolated, 31, body=body)
    B.record_verdict(B.item_by_id(31), "confirmed", "all three stores re-measured",
                     acceptance="the report re-derives from committed bytes",
                     acceptance_clauses=list(_AUTHORED))

    fm = _fm(p)
    assert list(fm.get("acceptance_clauses") or []) == list(_AUTHORED), (
        f"the graded contract is what triage authored: {fm.get('acceptance_clauses')}")
    graded_owed = list(fm.get("human_clauses") or [])
    assert graded_owed and graded_owed[-1] == owed[0], (
        f"the note reaches `human_clauses` verbatim: {graded_owed}")
    assert str(first) in graded_owed[-1], graded_owed[-1]
    assert not any(_SIZE_NOTE_MARK in c for c in (fm.get("acceptance_clauses") or [])), (
        f"no size note in the graded contract: {fm.get('acceptance_clauses')}")


def test_the_two_skips_stay_silent_with_the_note_route_on(tmp_path):
    """#2382 clause 4: the note changes nothing about when a demand is owed at all.

    Three things have to hold once the note path exists, because a note is exactly
    the kind of thing that leaks into the cases the skips were built to silence:

      * an under-bound, out-of-tree, unpinned witness still gains EXACTLY ONE clause
        at the default route, and under the owed route what it owes is the copy
        demand — not a size note. The `WITNESS_MAX_BYTES` marker is what tells those
        two apart, and it is asserted absent;
      * the absent-file skip stays a skip with the route on: bytes that are not there
        are owed no extract recipe either;
      * the basename-already-pinned skip stays a skip even when the candidate is an
        OVER-bound store — which is the case this round could have got wrong, since
        the size branch used to sit ahead of the tree probe and the tree probe is
        what establishes "no history covers these bytes". Bytes under history are owed
        neither a copy nor an extract (#2289 clause 3's phantom obligation, one list
        over).

    The positive control is the last block: the same over-bound store with a basename
    no tree holds, under the same route, does get the note — so an empty owed list
    above is a skip doing its work and not a generator that stopped firing.
    """
    witness = _witness(tmp_path)
    assert witness.stat().st_size < B.WITNESS_MAX_BYTES, "the under-bound control"
    body = _BODY_1869.format(witness=witness)

    out = B.add_witness_artifact_clause(_AUTHORED, body)
    assert len(out) == 2 and "backlog/data/iv-metrics.jsonl" in out[1], out
    clauses, owed = B.add_witness_artifact_clause(list(_AUTHORED), body,
                                                 route_to_owed=True)
    assert clauses == list(_AUTHORED), clauses
    assert len(owed) == 1 and "have no history" in owed[0], owed
    assert "WITNESS_MAX_BYTES" not in owed[0], (
        f"an under-bound witness is owed no size note: {owed[0]}")

    gone = tmp_path / "state" / "never-written" / "report.jsonl"
    assert not gone.exists(), "positive control: the absent case really is absent"
    clauses, owed = B.add_witness_artifact_clause(list(_AUTHORED),
                                                 _BODY_1869.format(witness=gone),
                                                 route_to_owed=True)
    assert clauses == list(_AUTHORED) and owed == [], (
        f"the absent-file skip must not gain a note: {clauses} {owed}")

    repo = _git_repo(tmp_path)
    _git_commit(repo, "data/report.jsonl")
    assert _is_tracked(repo, "data/report.jsonl"), "the pinned copy is under history"
    pinned = _over_bound(tmp_path, "report.jsonl", "lloyd-data")
    assert pinned.name == "report.jsonl", "same basename as the tracked copy"
    cited = (f"The 44 rows are in `{pinned}`, and the canonical copy sits at "
             f"{repo}/data/report.jsonl.")
    clauses, owed = B.add_witness_artifact_clause(list(_AUTHORED), cited,
                                                 route_to_owed=True)
    assert clauses == list(_AUTHORED) and owed == [], (
        f"bytes a tracked path already pins are owed neither clause nor note: "
        f"{clauses} {owed}")

    uncollected = _over_bound(tmp_path, "report-not-pinned.jsonl", "lloyd-data")
    _, owed2 = B.add_witness_artifact_clause(
        list(_AUTHORED), f"The 44 rows are in `{uncollected}`.", route_to_owed=True)
    assert len(owed2) == 1 and str(uncollected) in owed2[0], (
        f"positive control: the same store, unpinned basename, does get the note: "
        f"{owed2}")


def test_the_size_bound_prose_no_longer_promises_silence():
    """#2382: the two sentences that published the silence are rewritten, not kept.

    Both stated, as the rule's behaviour, that an over-bound token is dropped exactly
    like an absent one. They are the prose the next reader cites — the constant's own
    comment block, and the bullet in the emitter's docstring the gate's reviewer
    reads — so the diff that publishes the note has to retire them, and this node is
    what stops either sentence coming back behind the new behaviour.
    """
    src = Path(B.__file__).read_text(encoding="utf-8")
    assert "stays open until a real item hits the bound" not in src, (
        "the comment still defers the ruling this item made")
    assert "skipped exactly as an absent file is" not in src, (
        "the emitter's bullet still promises the skip is silent")
    assert "the way an absent file is skipped" not in src, (
        "the constant's comment still promises the skip is silent")
    assert "_over_bound_extract_demand" in src, "the note has a named builder"

    doc = " ".join(B.add_witness_artifact_clause.__doc__.split())
    assert "#2382" in doc, "the docstring names the ruling it now implements"
    assert "extract demand" in doc, doc[:400]
    assert "At most ONE over-bound note" in doc, (
        "the one-per-item shape is part of the contract the docstring states")


# ── #2513: a demand may not order one witness written over another ────────────
#
# The artifact name used to be lifted straight off the SOURCE file, so a source
# named `gate.json` was ordered onto `backlog/data/gate.json` — the slot #1883's
# witness has held since vault `cfe9a113` (round `SM_20260930_063800`, 34 newline
# characters, 1,143 bytes). Items #2228 and #2383 were handed that same path by a
# clause worded exactly like this one and stopped, writing a dated sibling instead;
# #2512's round obeyed the clause literally at vault `d5f9f542`, #1883's bytes were
# gone, and the three nodes that read them —
# `test_failure_ledger_witness::test_the_2228_gate_witness_is_a_dated_sibling_and_the_mirror_is_untouched`,
# `test_gate_tests_rung_parse::test_the_refusal_this_item_was_filed_from_is_committed_and_re_derivable`,
# `test_memory_ledger_bound::test_the_archived_gate_report_still_says_the_round_refused_on_skips_not_review`
# — went red on main. Those three are what prove the restored bytes; the four nodes
# here pin the naming rule that stops the demand that destroyed them. The convention
# the sibling follows is the one the two earlier items settled on by hand:
# `<date>.<item>-<source directory>-<name>`.

#: The stamp every naming node below pins, so a name asserted here is the name the
#: rule emits and not the name the calendar happened to be on when pytest ran.
_STAMP_2513 = "2026-10-10T23:30:00"


def _round_report(tmp_path: Path, source_dir: str = "SM_20261010_204036",
                  name: str = "gate.json") -> Path:
    """A gate report under a round id, in no git tree — the source #2512 cited.

    `~/.local/state/lloyd-automod/rounds/<round_id>/gate.json` on the live box, at
    the same depth, because the disambiguator this rule reaches for IS that round
    directory and the node has to be reading the same shape.
    """
    d = tmp_path / "state" / "lloyd-automod" / "rounds" / source_dir
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(f'{{"round_id": "{source_dir}", "ok": false}}\n', encoding="utf-8")
    assert B.in_git_tree(p) is False, f"the report is outside every tree: {p}"
    return p


def _vault_witness(tmp_path: Path, name: str = "gate.json",
                   body: str = '{"round_id": "SM_20260930_063800"}\n') -> Path:
    """Bytes the temporary vault already holds under a witness name someone owns."""
    p = tmp_path / "vault" / "backlog" / "data" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def test_a_confirmed_triage_never_orders_a_round_to_write_over_a_pinned_witness(
        tmp_path, isolated, monkeypatch):
    """#2513: the sentence that clobbered #1883's witness can no longer be emitted.

    The seam is the real one. `record_verdict` is where #2512's item acquired
    "copy `/home/alansrobotlab/.local/state/lloyd-automod/rounds/SM_20261010_204036/
    gate.json` to `backlog/data/gate.json`", so a node that only called the emitter
    would pass with the writer re-wording it back. Two things are asserted: the
    demand names a dated sibling carrying this item's id and the source round, and
    the pinned bytes are still on disk after the call — the harm was a destroyed
    witness, so a demand that merely *mentions* a different path while something
    else overwrites the slot is not what "fixed" means here.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2513)
    victim = _vault_witness(tmp_path)
    before = victim.read_bytes()
    src = _round_report(tmp_path)
    p = write_item(isolated, 2512, body=(
        f"Round `SM_20261010_204036` was voided by the sha rail; the report at "
        f"`{src}` is the witness."))

    item = B.item_by_id(2512)
    assert item is not None, "the item written above is readable by the id it names"
    B.record_verdict(item, "confirmed", "the void lines re-read",
                     acceptance="the refusal re-derives from committed bytes",
                     acceptance_clauses=list(_AUTHORED))

    owed = list(_fm(p).get("human_clauses") or [])
    assert len(owed) == 1 and "have no history" in owed[0], owed
    assert "`backlog/data/gate.json`" not in owed[0], (
        f"the demand still names the slot #1883 owns: {owed[0]}")
    assert "backlog/data/2026-10-10.2512-SM_20261010_204036-gate.json" in owed[0], owed[0]
    target = re.search(r"to `([^`]+)` in the vault", owed[0])
    cmd = re.search(r"wc -l -c < ([^`]+)`", owed[0])
    assert target and cmd, owed[0]
    assert target.group(1) == cmd.group(1), (
        f"the copy target and the proving command are two different paths: {owed[0]}")
    assert victim.read_bytes() == before, (
        "the pinned witness moved while the demand was being written")


def test_a_witness_name_the_vault_does_not_hold_keeps_the_plain_basename(
        tmp_path, isolated, monkeypatch):
    """The control, because a fix that dated every witness is a fix to #1756's shape.

    Same source, same item id, same clock — only the vault is empty — and the demand
    is `backlog/data/gate.json`, the bare basename #1756's convention puts on disk.
    Without this node the four above would be satisfied by a rule that simply
    refuses plain names, which would rename 135 delivered witnesses' worth of
    convention and still leave the actual collision unproven.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2513)
    free = tmp_path / "vault" / "backlog" / "data" / "gate.json"
    assert not free.exists(), "positive control: the slot really is free here"
    src = _round_report(tmp_path)
    out = B.add_witness_artifact_clause([], f"copy `{src}`", item_id=2512)
    assert len(out) == 1, out
    assert "`backlog/data/gate.json`" in out[0], out[0]
    assert _STAMP_2513[:10] not in out[0], (
        f"a free name must not be dated: {out[0]}")


def test_the_sibling_name_separates_two_sources_that_share_a_basename(tmp_path,
                                                                     monkeypatch):
    """The name has to be unique over sources, not merely different from the old one.

    Two items triaged on one day, each citing a different round's `gate.json`: the
    date alone collides, so the source directory is what keeps them apart, and the
    item id is what lets a reader get from the file back to the item that owes it.
    A third call with no item id — the owed-check and test callers — still lands
    somewhere unique, and the same source re-triaged on the same day yields the
    same name, so re-running triage keeps pointing at the bytes its last run asked
    for instead of minting a fresh copy each pass.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2513)

    def every_name_is_taken(artifact_dir, name):
        return True

    # Injected at the probe, not at the name builder, so the clause that is checked
    # below came out of the emitter's own wiring: a fix that built the right name in
    # a helper nobody calls would pass the helper's unit test and still clobber.
    monkeypatch.setattr(B, "_artifact_taken", every_name_is_taken)
    first = _round_report(tmp_path)
    second = _round_report(tmp_path, "SM_20261010_215012")

    one = B.add_witness_artifact_clause([], f"copy `{first}`", item_id=2512)
    two = B.add_witness_artifact_clause([], f"copy `{second}`", item_id=2513)
    assert len(one) == 1 and len(two) == 1, (one, two)
    assert "backlog/data/2026-10-10.2512-SM_20261010_204036-gate.json" in one[0], one[0]
    assert "backlog/data/2026-10-10.2513-SM_20261010_215012-gate.json" in two[0], two[0]
    assert one != two, "two rounds' reports cannot share one witness slot"

    again = B.add_witness_artifact_clause([], f"copy `{first}`", item_id=2512)
    assert again == one, "re-triage must re-demand its own bytes, not a second copy"

    no_id = B.add_witness_artifact_clause([], f"copy `{first}`")
    assert "backlog/data/2026-10-10.SM_20261010_204036-gate.json" in no_id[0], no_id[0]


def test_the_over_bound_note_takes_the_same_no_clobber_name(tmp_path, isolated,
                                                           monkeypatch):
    """#2382's note orders a vault write too, so it inherits the #2513 rule.

    Skipping the note would have left half the hazard standing: it commits an extract
    into `backlog/data/` by exactly the same route the copy demand does, so the name
    it chooses has to obey the same rule. The store is named `sessions.jsonl` rather
    than after any real witness, because this file is not one of the files allowed to
    name the retired promotions mirror
    (`test_no_reader_under_tests_or_scripts_opens_the_retired_mirror` refuses a new
    mention of it) and nothing here needs to.

    The note still ends on the sentence that keeps the size bound a bound, which is
    the tail `clean_clauses` truncates first — a longer name must not cost the one
    instruction that stops a round ordering the store whole.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2513)
    store = _over_bound(tmp_path, name="sessions.jsonl")
    victim = _vault_witness(tmp_path, "sessions.jsonl", body='{"row": 1}\n')
    before = victim.read_bytes()

    clauses, owed = B.add_witness_artifact_clause(
        list(_AUTHORED), _BODY_1869.format(witness=store), route_to_owed=True,
        item_id=2513)
    assert clauses == list(_AUTHORED), clauses
    assert len(owed) == 1 and _SIZE_NOTE_MARK in owed[0], owed
    assert "`backlog/data/sessions.jsonl`" not in owed[0], owed[0]
    assert "backlog/data/2026-10-10.2513-lloyd-automod-sessions.jsonl" in owed[0], \
        owed[0]
    assert owed[0].endswith("say so rather than ordering the store."), owed[0]
    assert victim.read_bytes() == before, (
        "the note was written to the store it warns about")


# ══ #2560: a RETIRED vault slot reads free to the probe, so the probe cannot be
# ══     the only thing that decides whether a name is offerable.
#
# `_artifact_taken` answers "free" for a path the vault deliberately deleted, and
# the mirror basename under the artifact directory is exactly that: #2064 deleted its
# 28,678 rows (vault
# `ffc04ce5`), #2243 moved the 44 rows that had re-landed there to a dated name (vault
# `7786c598`), and three assertions in `tests/test_failure_ledger_witness.py` (`:122`,
# `:326`, `:471`) keep it absent from the working tree. So the over-bound extract demand
# #2444 owed was aimed at the one slot the vault must not hold — and every round that
# obeyed such an order broke a rail (#2175→#2178, #2383→#2387, #2385→#2523).

#: The day the emitter is pinned to in this section, so the dated name is literal.
_STAMP_2560 = "2026-10-11T13:25:09"
#: The store shape #2444 owed 1 names: the live automod ledger, over the bound.
_LEDGER_2560 = Path.home() / ".local/state/lloyd-automod/promotions.jsonl"


def test_a_retired_witness_name_is_never_offered_as_free(tmp_path, isolated):
    """#2560 clause 1: for the retired mirror name the free branch must not run.

    The positive control is the production probe, not an injected answer: under
    `isolated` the vault is an empty temporary tree, so `_artifact_taken` really does
    report `promotions.jsonl` free — which is precisely the wrong answer for a slot the
    vault deleted, and the reason #2513's clobber fix left this hazard standing. The
    emitter therefore consults `_RETIRED_WITNESS_NAMES` before the probe, and a source
    with that basename goes to the dated sibling even with a `taken` that says free.

    The other half is the shape the overwhelmingly common demand must keep: a name the
    vault does not hold and never held still comes back as the bare basename
    (`backlog/data/iv-metrics.jsonl` form), so this rule does not turn every witness
    into a dated monster.
    """
    assert B._artifact_taken(B.WITNESS_ARTIFACT_DIR, "promotions.jsonl") is False, (
        "positive control: the probe reads the retired slot as free — that is the bug")

    dated = B._witness_artifact(_LEDGER_2560, day="2026-10-11", item_id=2444)
    assert dated == "backlog/data/2026-10-11.2444-lloyd-automod-promotions.jsonl", dated
    assert dated != f"{B.WITNESS_ARTIFACT_DIR}/promotions.jsonl", dated

    # The same rule with the probe explicitly answering "free", which is the literal
    # wording of the clause: the dated branch fires anyway.
    assert B._witness_artifact(_LEDGER_2560, taken=lambda d, n: False,
                               day="2026-10-11", item_id=2444) == dated

    # ... and an ordinary free name is untouched.
    assert B._witness_artifact(tmp_path / "state/qmd/index.db",
                               taken=lambda d, n: False) == "backlog/data/index.db", (
        "a free name nobody retired was rewritten into a dated one")
    assert B._witness_artifact(tmp_path / "state/lloyd-automod/sessions.jsonl",
                               taken=lambda d, n: False) == "backlog/data/sessions.jsonl"
    # #3398 moved the DATED requirement off this set's literal membership and onto
    # `_witness_name_must_be_dated`, which also answers yes for a rolling state file
    # (the section below). What this set still owns, and what is pinned here, is that
    # both retired names reach it BY BASENAME: the full retired path is legal in only
    # eight files under tests/ and scripts/, and backlog.py is not one of them.
    assert B._witness_name_must_be_dated("promotions.jsonl") is True
    assert B._witness_name_must_be_dated("landed_outcomes.jsonl") is True
    assert not any("/" in n for n in B._RETIRED_WITNESS_NAMES), (
        f"a member stopped being a basename: {sorted(B._RETIRED_WITNESS_NAMES)}")


def test_the_over_bound_demand_for_2444_names_a_dated_extract(tmp_path, monkeypatch):
    """#2560 clause 2: the note asks for the extract, not for the retired slot.

    Same store shape (over `WITNESS_MAX_BYTES`, in `lloyd-automod/`, named after the
    retired mirror) and the same item id the demand was issued for, at a pinned day so
    the expected name is literal rather than reconstructed. Three things must hold at
    once: the artifact is the dated sibling and the retired slot appears nowhere in the
    note (a note that named both would let a round commit to the wrong one), the
    re-derive command is `wc -l -c` on THAT artifact, and the note still ends on the
    fallback sentence — the dated name is longer, and the tail is the first thing
    `clean_clauses` truncates.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2560)
    store = _over_bound(tmp_path)          # <tmp>/state/lloyd-automod/promotions.jsonl
    assert store.name in B._RETIRED_WITNESS_NAMES, store

    note = B._over_bound_extract_demand(store, item_id=2444)
    assert note, "the demand went silent on the store it exists for"
    assert "backlog/data/2026-10-11.2444-lloyd-automod-promotions.jsonl" in note, note
    assert f"`{B.WITNESS_ARTIFACT_DIR}/promotions.jsonl`" not in note, note
    assert ("`wc -l -c < backlog/data/2026-10-11.2444-lloyd-automod-promotions.jsonl`"
            in note), note
    assert note.endswith("say so rather than ordering the store."), note
    assert len(note) <= B.CLAUSE_MAX_CHARS, (
        f"{len(note)} chars, past the {B.CLAUSE_MAX_CHARS} the budget truncates at")
    assert B.clean_clauses([note], limit=1) == [note], (
        "`clean_clauses` rewrote the note, and the tail is what it drops")


def test_the_live_ledger_demand_for_2444_names_no_retired_slot(monkeypatch):
    """#2560 clause 2 against the store the item actually cites, unpinned day.

    The node above pins the rule on a fixture; this one reads the production emitter on
    the real path, with nothing stubbed, because the claim under test is about THAT
    store: 32,396,710 bytes over a 1,048,576 bound. The day is whatever today is, so
    the assertion is the shape plus the item id, and the artifact named must be the one
    `_witness_artifact` names for the same source — the demand and the emitter cannot
    drift apart, or re-triage asks for bytes nobody was told to write.
    """
    if not _LEDGER_2560.is_file():
        pytest.skip(f"the ledger this demand is about is not on this machine: "
                    f"{_LEDGER_2560}")
    note = B._over_bound_extract_demand(_LEDGER_2560, item_id=2444)
    art = B._witness_artifact(_LEDGER_2560, item_id=2444)
    assert note, "the demand went silent on a store over the bound"
    assert f"`{art}`" in note, f"{note}\n!= emitted {art}"
    assert art.startswith(f"{B.WITNESS_ARTIFACT_DIR}/{B.now_stamp()[:10]}.2444-"), art
    assert art.endswith("-lloyd-automod-promotions.jsonl"), art
    assert f"`{B.WITNESS_ARTIFACT_DIR}/promotions.jsonl`" not in note, note
    assert note.endswith("say so rather than ordering the store."), note


def test_re_demanding_a_retired_name_asks_for_the_same_dated_bytes(monkeypatch):
    """#2560 clause 3: the second demand points at the first one's bytes.

    The extract is published once, so a re-triage that named a NEW file each pass would
    order a second copy of the same 870,849 bytes forever and leave the first one
    orphaned. Nothing about the dated branch is random or stateful — same day, same
    source directory, same item id — so calling the emitter twice and the generator
    twice must return one answer, byte for byte. Different item ids on the same store
    still separate, which is what keeps two items' extracts from colliding in the one
    name.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_2560)
    first = B._witness_artifact(_LEDGER_2560, item_id=2444)
    assert first == B._witness_artifact(_LEDGER_2560, item_id=2444), (
        "re-triage renamed the artifact, so it re-orders the bytes it already demanded")
    note_1 = B._over_bound_extract_demand(_LEDGER_2560, item_id=2444)
    note_2 = B._over_bound_extract_demand(_LEDGER_2560, item_id=2444)
    assert note_1 == note_2, "the note itself moved between two calls"
    other = B._witness_artifact(_LEDGER_2560, item_id=9999)
    assert other != first and other.endswith("-promotions.jsonl"), (
        f"a second item on the same store collided: {other}")


LANDED_JOURNAL = Path.home() / ".local/state/lloyd-automod/landed_outcomes.jsonl"
LANDED_DATED = "backlog/data/2026-10-16.2861-lloyd-automod-landed_outcomes.jsonl"


def test_the_live_landed_outcomes_journal_demands_a_dated_sibling():
    """#2879: `landed_outcomes.jsonl` is the second retired basename, and its reason is
    the opposite of the first one's.

    `promotions.jsonl` is retired because the vault had it and gave it back. This one
    was never in the vault: it is the rolling append-only journal the autonomy job
    appends a row to each day, and its ~30 KB is far under
    `WITNESS_MAX_BYTES` 1,048,576, so `_artifact_taken` reads the bare slot as FREE
    and the dated branch never fires — the probe at this node's writing printed
    the bare slot under the witness directory both ways, which is a demand for an
    undated
    snapshot of a file that keeps moving. #2861 already had to route around that by
    hand: the committed witness is `…2026-10-16.2759-landed-outcomes-witness.jsonl`,
    a name `_witness_artifact` never produces for this source, so the demand and the
    emitter were free to disagree about where the bytes live. The ban is what stops
    the two drifting again.
    """
    dated = B._witness_artifact(LANDED_JOURNAL, day="2026-10-16", item_id=2861)
    assert dated == LANDED_DATED, dated
    # Forced "free": a slot the vault does not hold is exactly the case the name alone
    # used to get wrong, so the dated answer must not depend on the probe.
    assert B._witness_artifact(LANDED_JOURNAL, taken=lambda d, n: False,
                               day="2026-10-16", item_id=2861) == LANDED_DATED
    # Composed from the emitter's own directory constant rather than spelled: the
    # absence grep clause 1 states covers tests/ as well as scripts/ and app/, and a
    # rail that forbids a slot still has to be able to name it.
    bare = f"{B.WITNESS_ARTIFACT_DIR}/{LANDED_JOURNAL.name}"
    assert bare not in dated, (
        f"the bare slot came back out of a retired basename: {dated}")


def test_the_landed_outcomes_demand_text_agrees_with_the_emitter():
    """clause 3: a triage demand for the live journal asks for the dated sibling, in
    the SAME bytes the emitter would name — the drift that made #2861 hand-name
    `...-landed-outcomes-witness.jsonl` for a store the emitter calls
    `landed_outcomes.jsonl` is what this rail exists to stop.

    The DEFAULT probe is deliberate: `probe=lambda p: True` means "these bytes are
    already in a git tree", which is the precondition that says no clause is needed
    at all, and the call then returns the contract untouched. A journal under the
    state dir has no history, so the production probe is what a real triage pass
    uses. (Measured: with the always-True probe the clause never fires.)

    The date is read OUT OF THE NOTE and fed back to `_witness_artifact` rather than
    computed twice, so the agreement assertion cannot fail on a midnight rollover
    between two `date.today()` calls.
    """
    src = str(Path.home() / ".local/state/lloyd-automod/landed_outcomes.jsonl")
    body = ("Store the JSONL under `~/.local/state/lloyd-automod/landed_outcomes.jsonl`. "
            "Commit it in a file under the vault.")
    contract = ["1. The journal's figures are quoted in the note"]
    out = B.add_witness_artifact_clause(list(contract), body, item_id=2861)
    assert out != contract and len(out) == len(contract) + 1, out
    note = out[-1]
    assert len(note) <= B.CLAUSE_MAX_CHARS, (
        f"the clause this store generates is {len(note)} chars against the "
        f"{B.CLAUSE_MAX_CHARS}-char cap")
    named = re.findall(r"backlog/data/[^`\s]+", note)
    assert named, f"the demand names no destination under the witness dir: {note}"
    bare = f"{B.WITNESS_ARTIFACT_DIR}/{LANDED_JOURNAL.name}"
    assert not any(x in (bare, bare + ".jsonl") for x in named), (
        f"the demand orders the bare rolling slot again: {named}")
    m = re.fullmatch(r"backlog/data/(\d{4}-\d{2}-\d{2})\.2861-"
                     r"lloyd-automod-landed_outcomes\.jsonl", named[0])
    assert m, f"the destination is not date-and-item-stamped for THIS basename: {named}"
    assert named[0] == B._witness_artifact(src, day=m.group(1), item_id=2861), (
        "the demand and the emitter disagree on the name — which is exactly how "
        "#2861 ended up with a committed witness name no emitter produces")
# ══ #3398: a source a live process REWRITES is dated by rule, not by a hand-list.
#
# `_RETIRED_WITNESS_NAMES` was the only thing standing between the free branch and the
# bare slot, and a hand-list only covers what someone remembered. `data_watch.json` is
# the third rolling basename aimed at that slot (`promotions.jsonl` #2064,
# `landed_outcomes.jsonl` #2879) and the first that was never even named: as triaged,
# `backlog/3095-…md:90` and `backlog/3153-…md:119` already carried
# "copy `~/.local/state/lloyd-guardian/data_watch.json` to
# `backlog/data/data_watch.json` … re-derive … with `wc -l -c`", against a file the data
# watcher rewrites every `PERSIST_EVERY_SECONDS = 60.0`
# (agent-services/guardian/vaultwatch.py:66, fired at :530) — measured at 626 bytes at
# 11:57, 625 at 11:59 and 626 again at 12:00 during that triage. The dating now comes
# from one registry, `_ROLLING_STATE_NAMES`, and the four nodes below are the directions
# that rule has to hold in: a declared source dates, an undeclared one does not, the
# emitted NOTE says the dated copy, and a fifth declared source dates with no edit to the
# ban.

#: The day pinned for this section, so every expected name below is literal.
_STAMP_3398 = "2026-10-26"


def _state_store(tmp_path: Path, name: str, sub: str = "lloyd-guardian") -> Path:
    """A live state file where one lives: a guardian-style state dir, on disk, outside
    every git tree and well under the witness bound.

    The two assertions are the fixture's whole purpose, not decoration: the free-name
    probe must REALLY answer "free" for the slot, because that answer is the branch that
    emitted the undated demand. A fixture the probe called taken would pass every node
    below against the pre-#3394 code too, and a test that cannot fail is worse than none.
    """
    d = tmp_path / "state" / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text('{"checks": {"_pipeline": 63}, "last_run": "2026-10-26T11:59:02Z"}\n',
                 encoding="utf-8")
    assert B.in_git_tree(p) is False, f"the fixture must sit outside every tree: {p}"
    assert B._artifact_taken(B.WITNESS_ARTIFACT_DIR, name) is False, (
        "positive control: the free-name probe must read this slot as free — that is "
        "exactly the answer that produced the undated demand")
    return p


def test_a_declared_rolling_source_is_demanded_at_a_dated_name(tmp_path):
    """#3398 clause 1: for a file a live process rewrites, the free branch must not run.

    The registry is what dates it, and the registry is keyed on the basename the owning
    process declares: `data_watch.json` is `agent-services/guardian/datawatch.py:1275
    state_file`, and the copy demanded of it is re-derived with `wc -l -c`, which goes
    false on the next persist. Both the production probe (the isolated fixture's vault is
    empty, so it really does say "free") and a probe explicitly forced to say "free" must
    return the dated sibling — the two ways the bare slot used to escape.
    """
    src = _state_store(tmp_path, "data_watch.json")
    assert "data_watch.json" in B._ROLLING_STATE_NAMES, "the registry is the rule"
    want = "backlog/data/2026-10-26.3398-lloyd-guardian-data_watch.json"

    assert B._witness_artifact(src, day=_STAMP_3398, item_id=3398) == want
    assert B._witness_artifact(src, taken=lambda d, n: False,
                               day=_STAMP_3398, item_id=3398) == want
    bare = f"{B.WITNESS_ARTIFACT_DIR}/data_watch.json"
    assert bare not in want, want
    assert B._witness_name_must_be_dated("data_watch.json") is True


def test_the_emitted_demand_for_a_rolling_source_offers_a_dated_copy(tmp_path,
                                                                     monkeypatch):
    """#3398 clause 1 across the seam that matters: the NOTE a later round obeys.

    The hazard was never the string the emitter returns; it is the sentence an item's
    owed list publishes and some future round commits to. So this drives the real
    producer — `add_witness_artifact_clause` on the owed route, over body text citing
    the watcher's state file — and asks three things of the demand it writes: the
    destination is the dated sibling, the bare `backlog/data/data_watch.json` appears
    nowhere in the note, and the re-derive command is `wc -l -c` over THAT artifact, so
    the figure the item quotes is re-derived from bytes that cannot move.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: f"{_STAMP_3398}T12:05:00")
    src = _state_store(tmp_path, "data_watch.json")
    artifact = "backlog/data/2026-10-26.3398-lloyd-guardian-data_watch.json"

    clauses, owed = B.add_witness_artifact_clause(
        list(_AUTHORED), _BODY_1869.format(witness=src), route_to_owed=True,
        item_id=3398)

    assert clauses == list(_AUTHORED), f"the graded list is untouched: {clauses}"
    assert len(owed) == 1, owed
    note = owed[0]
    assert f"to `{artifact}`" in note, note
    assert "`backlog/data/data_watch.json`" not in note, (
        f"the demand still offers the undated slot: {note}")
    assert f"`wc -l -c < {artifact}`" in note, note
    assert len(note) <= B.CLAUSE_MAX_CHARS, (
        f"{len(note)} chars, past the {B.CLAUSE_MAX_CHARS} clean_clauses truncates at")


def test_an_undeclared_source_with_a_free_name_keeps_the_bare_slot(tmp_path):
    """#3398 clause 2: the key is the DECLARATION, not the directory.

    `state/qmd/index.db` and `state/lloyd-automod/sessions.jsonl` are pinned bare here
    as they are in #2560's node, and #2560's node already says why: `sessions.jsonl` is
    a rolling store in real life, so a "anything under a state dir" heuristic would have
    rewritten both of them into dated names. The third case is the discriminator: an
    UNDECLARED file in the SAME directory as a declared one — `ALERT.md` beside
    `data_watch.json` — stays bare while its neighbour dates. Same directory, different
    answer, which is only possible if the rule reads the registry.
    """
    free = lambda d, n: False                                    # noqa: E731
    assert B._witness_artifact(tmp_path / "state/qmd/index.db",
                               taken=free) == "backlog/data/index.db"
    assert B._witness_artifact(tmp_path / "state/lloyd-automod/sessions.jsonl",
                               taken=free) == "backlog/data/sessions.jsonl"

    neighbour = _state_store(tmp_path, "ALERT.md")
    assert "ALERT.md" not in B._ROLLING_STATE_NAMES, "the fixture is the undeclared one"
    assert B._witness_artifact(neighbour, taken=free,
                               day=_STAMP_3398) == "backlog/data/ALERT.md"
    declared = _state_store(tmp_path, "data_watch.json")
    assert B._witness_artifact(declared, taken=free, day=_STAMP_3398,
                               item_id=None) == (
        "backlog/data/2026-10-26.lloyd-guardian-data_watch.json"), (
        "the two files in one directory came back the same shape")


def test_a_fifth_rolling_source_dates_without_touching_the_ban(tmp_path, monkeypatch):
    """#3398 clause 4: the registry is the single knob, and the ban is a separate one.

    The whole point of deriving the rule instead of hand-listing is that the NEXT
    guardian state file is dated by the rule. `pool-silence.json` is the shape of one
    (`agent-services/guardian/poolwatch.py:56 STATE_NAME`) and is deliberately NOT a
    member today: adding it to the registry alone must date its witness, leave the
    retired set's membership exactly as it was, and leave a name in neither set on the
    bare convention. Run against the pre-#3398 emitter this fails on the first assert,
    which is what makes it the clause's rail rather than its description.
    """
    before = set(B._RETIRED_WITNESS_NAMES)
    fifth = "pool-silence.json"
    assert fifth not in B._ROLLING_STATE_NAMES, "the fifth must be unregistered today"
    monkeypatch.setattr(B, "_ROLLING_STATE_NAMES",
                        B._ROLLING_STATE_NAMES | {fifth})

    src = _state_store(tmp_path, fifth)
    assert B._witness_artifact(src, taken=lambda d, n: False, day=_STAMP_3398,
                               item_id=3398) == (
        "backlog/data/2026-10-26.3398-lloyd-guardian-pool-silence.json")
    assert set(B._RETIRED_WITNESS_NAMES) == before, (
        "the banned-name set moved, which is the collapse this clause forbids")
    assert B._witness_artifact(tmp_path / "state/lloyd-guardian/pool-report.md",
                               taken=lambda d, n: False) == (
        "backlog/data/pool-report.md"), "a name in neither set lost its bare slot"


#: The day and item #3644's triage measured the emitter against, kept as this node's
#: arguments so the expected name is exactly the one a re-triage re-derives.
_STAMP_3644 = "2026-10-31"
_ITEM_3644 = 3364
_PROPOSALS_NAME = "conversation-relation-proposals.json"


def test_the_proposals_store_is_a_declared_rolling_source(tmp_path, monkeypatch):
    """#3644. `conversation-relation-proposals.json` joins the registry, so a witness of
    it can no longer take the bare slot — and the registry gained one name, not a rule.

    #3480 died on this. Its clause 1 demanded bytes `cmp`-identical to
    `backlog/data/conversation-relation-proposals.json` and its clause 2 demanded those
    bytes report the counts of 2026-10-26, but #51 rewrites that store nightly: five runs
    replaced the file between the demand and the round, and the figures existed nowhere.
    Dating the slot by rule is what stops the next demand arriving already stale — the day
    in the name is the moment the snapshot was cut, which is the whole point of #2769.

    The direction that matters is the negative one, so it is seeded: the copy below takes
    the member OUT of the set and asserts the bare name comes back. A node that asserted
    only the dated name would stay green if the registry had been widened by a pattern
    instead of a name, and `state/qmd/index.db` and `sessions.jsonl` are pinned bare
    elsewhere precisely because a pattern would have swallowed them.
    """
    before = set(B._ROLLING_STATE_NAMES)
    assert _PROPOSALS_NAME in B._ROLLING_STATE_NAMES, (
        "the proposals store is not a declared rolling source, so a witness of it still "
        "takes the undated bare slot that cost #3480 its round")

    src = _state_store(tmp_path, _PROPOSALS_NAME, sub="_pipeline")
    got = B._witness_artifact(src, taken=lambda d, n: False, day=_STAMP_3644,
                              item_id=_ITEM_3644)
    assert got == (f"backlog/data/{_STAMP_3644}.{_ITEM_3644}"
                   f"-_pipeline-{_PROPOSALS_NAME}"), (
        f"the emitter answered {got!r} for a source whose parent directory is "
        "`_pipeline`; the tag is the source directory, so this is the name a re-triage "
        "of #3364's six demand sites re-derives")
    assert got != f"backlog/data/{_PROPOSALS_NAME}", (
        "the bare slot is still on offer for a file #51 rewrites nightly")
    assert B._witness_name_must_be_dated(_PROPOSALS_NAME) is True, (
        "the predicate and the emitter disagree: the name is in the registry but the "
        "rule that reads it did not fire")

    without = before - {_PROPOSALS_NAME}
    assert without != before, "the member is not removable, so the seed tests nothing"
    monkeypatch.setattr(B, "_ROLLING_STATE_NAMES", frozenset(without))
    seeded = B._witness_artifact(src, taken=lambda d, n: False, day=_STAMP_3644,
                                 item_id=_ITEM_3644)
    assert seeded == f"backlog/data/{_PROPOSALS_NAME}", (
        f"with the member removed the emitter still answered {seeded!r}, so the dated "
        "name above is not this member's doing and the node proves nothing")
    assert B._witness_name_must_be_dated(_PROPOSALS_NAME) is False, (
        "the predicate fired for a name in neither registry — the pattern that "
        "`state/qmd/index.db` and `sessions.jsonl` are pinned bare to forbid")
    assert set(B._ROLLING_STATE_NAMES) == without, "the seed never applied"

    assert set(B._RETIRED_WITNESS_NAMES) == {"promotions.jsonl",
                                             "landed_outcomes.jsonl"}, (
        "the retired-slot ban moved while the registry was widened; the two are "
        "separate judgements and #3398's rail above exists to keep them apart")
    assert B._witness_name_must_be_dated("pool-report.md") is False, (
        "an undeclared basename dates too, so the registry widened by a rule")
    assert B._witness_artifact(tmp_path / "state/_pipeline/pool-report.md",
                               taken=lambda d, n: False) == (
        "backlog/data/pool-report.md"), (
        "a name in neither set, sitting in the SAME directory as the source above, lost "
        "its bare slot — the half that widened is the basename, not the path")


# ---------------------------------------------------------------------------
# #3175 — an over-bound demand points at the extracts it would duplicate.
#
# `_witness_artifact`'s stem is `{day}.{item_id}-{tag}`, so two demands about one
# store from two items name two files, and #3174 used that to order 98,304 bytes of
# `workers.db` schema that `backlog/data/2026-10-14.2471-lloyd-data-workers.db`
# already held. The emitted NAME is unchanged (#2769 measured zero byte-identical
# pairs across 83 committed artifacts and closed cross-day reuse on that evidence);
# what changed is that the note now says what the vault already holds.
# ---------------------------------------------------------------------------


def _sibling_store(tmp_path: Path, rel: str = "lloyd-data/workers.db"):
    """An over-bound store, spelled the way a real demand spells it, plus the
    committed extracts of it the vault already holds. Returns the `~/…` spelling.

    The spelling matters: the pointer must FIT, and a `tmp_path` absolute prefix is
    ~70 characters the real `~/lloyd-data/workers.db` does not pay. A fixture on the
    long spelling would only ever reach the ladder's drop-the-pointer rung, and the
    node would pass with the pointer never emitted — a green test for an absent
    behaviour, which is the failure mode this whole item is about.

    Beside the store's two real siblings sit a sibling STORE (`users.db`: same
    parent, same tag, different name — must not be counted) and a markdown witness
    note on the same stem (a note ABOUT an extract, not one).
    """
    d = tmp_path / "state" / Path(rel).parent
    d.mkdir(parents=True, exist_ok=True)
    store = d / Path(rel).name
    store.write_bytes(b'{"row": 1}\n' * (B.WITNESS_MAX_BYTES // 10 + 1))
    assert store.stat().st_size > B.WITNESS_MAX_BYTES, "the fixture is over the bound"
    tag, stem = Path(rel).parent.name, Path(rel).name
    for n in (f"2026-10-13.2670-{tag}-{stem}", f"2026-10-14.2471-{tag}-{stem}"):
        _vault_witness(tmp_path, n, body="x")
    _vault_witness(tmp_path, f"2026-10-14.2471-{tag}-{stem}-witness.md")
    _vault_witness(tmp_path, f"2026-10-14.2471-{tag}-users.db", body="x")
    return f"~/state/{rel}"  # `~` is never expanded away: the note quotes the
                                       # spelling the demand was written with.


def test_an_over_bound_demand_names_the_family_the_store_already_has(tmp_path,
                                                                    monkeypatch):
    """#3175 clauses 1 and 2: the note names a pattern a committed extract matches,
    and asks for the figure to be measured over those before a new file is written.

    The exhibited failure was #3174 ordering a `workers.db` extract whose bytes item
    2471 had already committed. The note cannot list ten paths — `CLAUSE_MAX_CHARS`
    is 600 and `clean_clauses` truncates from the END, which is the fallback — so it
    carries one glob and a count, and the command to run over them. The count is what
    makes the glob checkable: a reader who runs it and finds none has a contradiction
    to report, not an instruction to ignore.
    """
    store = _sibling_store(tmp_path)
    note = B._over_bound_extract_demand(store, item_id=2703)
    glob = [g for g in re.findall(r"`(backlog/data/[^`]+)`", note) if "*" in g]
    assert glob, f"no dated-sibling family in the note: {note}"
    vdir = tmp_path / "vault" / "backlog" / "data"
    matched = sorted(p.name for p in vdir.glob(glob[0].split("/")[-1]))
    assert matched, f"the family matched nothing: {glob[0]}"
    assert "2026-10-14.2471-lloyd-data-workers.db" in matched, (
        f"the pattern does not reach the extract #3174 would have duplicated: "
        f"{glob[0]} saw {matched}")
    assert "2026-10-14.2471-lloyd-data-users.db" not in matched, (
        f"the glob counts another store's extract; the name is what separates two "
        f"stores sharing a directory: {glob[0]}")
    assert "2026-10-14.2471-lloyd-data-workers.db-witness.md" not in matched and \
        "2026-10-14.2471-lloyd-data-workers-witness.md" not in matched, (
        "a witness NOTE was counted as an extract of the store")
    assert "`backlog/data/*-lloyd-data-workers.db`" in note, (
        f"the family named is not this store's: {note}")
    assert "Measure the 2 committed extracts under" in note, (
        f"measuring the committed extracts is not what the note asks FIRST, or the "
        f"count is wrong: {note}")
    assert "publish a new file only if none reproduces the figure" in note, (
        f"nothing makes a new file the last resort: {note}")
    assert B._committed_witness_siblings(store) == 2, (
        "the count in the note and the probe disagree — one of them is counting the "
        "decoy store or the witness note")


def test_a_store_the_vault_holds_nothing_about_names_only_its_own_artifact(tmp_path,
                                                                          monkeypatch):
    """#3175 clause 3: with no committed extract the note is #2382's text, and an
    absent vault tree raises nothing.

    The probe reads `app.paths.VAULT_ROOT` through the module at call time — the seam
    `_artifact_taken` uses — so both halves are reachable: an empty temporary vault,
    and a vault root that is not a directory at all. Under the gate `~/obsidian` does
    not exist, which is why the degradation is load-bearing: a probe that raised there
    would take the whole demand down with it, and a demand that goes silent is how a
    store stops being witnessed at all.
    """
    store = _sibling_store(tmp_path)
    vdir = tmp_path / "vault" / "backlog" / "data"
    for stale in sorted(vdir.iterdir()):
        stale.unlink()
    assert B._committed_witness_siblings(store) == 0, "fixture: the vault is not empty"

    empty = B._over_bound_extract_demand(store, item_id=2703)
    assert "`backlog/data/*" not in empty and "Measure the" not in empty, (
        f"an empty vault produced a sibling pointer: {empty}")
    art = B._witness_artifact(store, item_id=2703)
    named = re.findall(r"`(backlog/data/[^`]+)`", empty)
    assert named and all(n == art for n in named), (
        f"with nothing committed the note pointed somewhere other than the artifact it "
        f"orders ({art}): {named}")

    monkeypatch.setattr("app.paths.VAULT_ROOT", tmp_path / "no-such-vault")
    assert B._committed_witness_siblings(store) == 0, (
        "an unreadable vault counted something instead of degrading to none")
    absent = B._over_bound_extract_demand(store, item_id=2703)
    assert absent == empty, (
        "a missing vault tree changed the demand's wording. The pre-fix behaviour is "
        f"the answer there — not a blank, not a raise:\n{absent}\n!=\n{empty}")


def test_the_sibling_pointer_is_bought_within_the_note_budget_and_never_by_truncation(
        tmp_path):
    """#3175 clause 4: with the pointer added, every form still fits the budget the
    clause has to survive, and the store with siblings still gets the pointer.

    `CLAUSE_MAX_CHARS` is 600 and `clean_clauses` truncates from the END, so length
    alone is not the property: the fallback ("…rather than ordering the store") is
    what the ceiling exists to say, and it sits last. A pointer that pushed it past
    the cut would have made this fix the cause of the failure #2382 rules against. The
    ladder therefore trades phrasing first (the roomy lead, `is over … byte ceiling:
    do not order it whole. What is owed is an extract of it — …`, gives way to the
    compact lead) and only then drops the pointer. `~/.cache/qmd/
    index.sqlite` is the short case that must keep its roomy "committed to" wording.
    """
    limit = f"{B.WITNESS_MAX_BYTES:,}"
    store = _sibling_store(tmp_path)
    vdir = tmp_path / "vault" / "backlog" / "data"
    cases = [store,
             "~/lloyd-data/_pipeline/reflection/"
             "a-quite-long-live-store-name-that-keeps-going.sqlite",
             "~/.local/state/lloyd-request-manifests/manifests/"
             "2026-09-30-deeply-nested-request-manifest-export.ndjson",
             "~/.cache/qmd/index.sqlite"]
    for w in cases:
        tail = B._witness_family_tail(B._witness_target(w))
        _vault_witness(tmp_path, f"2026-10-01.111{tail}", body="x")
        _vault_witness(tmp_path, f"2026-10-02.222{tail}", body="x")
        note = B._over_bound_extract_demand(w)
        assert len(note) <= B.CLAUSE_MAX_CHARS, (
            f"{len(note)} chars over {B.CLAUSE_MAX_CHARS} for {w}: {note}")
        assert note.rstrip(".").endswith("rather than ordering the store"), (
            f"the pointer pushed the fallback past the cut: {note}")
        assert B.clean_clauses([note]) == [note], (
            f"the truncator the note has to survive cut it: {note}")
        assert w in note and "WITNESS_MAX_BYTES" in note and limit in note, note
        # #3942 changed WHICH concrete artifact is ordered — the newest committed extract of
        # the source, or the fresh dated name where no extract exists and where an extract's
        # longer name cannot be afforded inside the note budget (this shape, the longest
        # store name in the file, is that second case) — but not the property this line
        # carries: a demand always names ONE concrete destination, never only the pointer's
        # glob. Which of the two names, and why, is graded by
        # `test_an_over_bound_demand_names_the_extract_the_vault_already_commits` and
        # `test_the_re_aim_is_untaken_rather_than_cost_the_fallback_its_own_sentence`; this
        # node is the budget walk, and a budget walk that hard-codes one destination stops
        # being able to see a destination change.
        dests = set(_demanded_paths(note))
        assert len(dests) == 1 and next(iter(dests)).endswith(
            B._witness_target(w).name), (
            f"the ordered artifact stopped being named once the pointer arrived: {note}")
    # The roomy wording is a budget question, and the measured answer is that a store
    # WITH siblings cannot carry it: with `workers.db`'s family pattern interpolated the
    # roomy form is 662 characters against the 600 bound, the compact lead is 558 (#3894
    # moved both: the roomy lead lost 29 characters of scaffolding and gained the 19 of
    # `as at the reading`, which is why the compact figure is 3 over its old 555). So
    # the trade is real and it is phrasing only — and it is bounded, because `~/.cache/
    # qmd/index.sqlite` with nothing committed keeps #2382's roomy sentence verbatim (the
    # empty-vault case the pre-existing node pins).
    vdir.mkdir(parents=True, exist_ok=True)
    qmd = "~/.cache/qmd/index.sqlite"
    for stale in sorted(vdir.iterdir()):
        if "index.sqlite" in stale.name:
            stale.unlink()
    assert ("committed to `backlog/data/index.sqlite`"
            in B._over_bound_extract_demand(qmd)), (
        "a store with nothing committed lost its roomy wording")
    pointed = B._over_bound_extract_demand(store)
    assert "Measure the 4 committed extracts under" in pointed, (
        f"the store with siblings settled for wording with no pointer: {pointed}")
    assert "`backlog/data/*-lloyd-data-workers.db`" in pointed, pointed
    assert "else say so rather than ordering the store." in pointed, (
        "the pointer detached the sentence that closes the bound")
    assert len(pointed) <= B.CLAUSE_MAX_CHARS, pointed


def test_the_docstring_says_how_far_the_name_actually_repeats(tmp_path, monkeypatch):
    """#3175 clause 5: the sentence that re-triaging "re-asks for the same dated
    file" was only ever true of one item re-triaged twice in one day.

    That sentence is what made a second item's demand read as a restatement rather
    than a fresh copy, so the node pins both halves of the correction — the extent
    ("same day AND the same item id") and the exhibit (item 3174 ordering what item
    2471 had committed) — and then measures the arithmetic instead of trusting the
    prose: three names for one store, and the one pair that does repeat.
    """
    doc = B._over_bound_extract_demand.__doc__ or ""
    assert "same day AND the same item id" in doc, (
        f"the docstring still implies unqualified reuse: {doc[:300]}")
    assert "two demands about ONE store from two different" in doc, (
        "the docstring never names the case that actually broke: two items, one store")
    assert "3174" in doc and "2471" in doc, (
        "the exhibit is not named, and a rule with no exhibit gets re-litigated")

    _sibling_store(tmp_path)          # puts `workers.db` in the vault
    (tmp_path / "vault" / "backlog" / "data" / "workers.db").write_bytes(b"x")
    same = B._witness_artifact("~/state/lloyd-data/workers.db", day="2026-10-23",
                              item_id=2703)
    again = B._witness_artifact("~/state/lloyd-data/workers.db", day="2026-10-23",
                               item_id=2703)
    other_item = B._witness_artifact("~/state/lloyd-data/workers.db", day="2026-10-23",
                                    item_id=3175)
    other_day = B._witness_artifact("~/state/lloyd-data/workers.db", day="2026-10-22",
                                   item_id=2703)
    assert ".2703-" in same and ".3175-" in other_item and ".2703-" in other_day
    assert "2026-10-23" in same and "2026-10-22" in other_day
    assert same != other_item and same != other_day, (
        f"the name moved for a pair the docstring calls stable, or held for one it "
        f"calls moving: {same} / {other_item} / {other_day}")
    assert again == same, (
        "the same item on the same day no longer names the same file — the one half "
        "of the reuse claim the corrected docstring still makes")


# ══════════════════════════════════════════════════════════════════════════
# #3218 — the guard does the `cp` itself, for the one family whose bytes are
# already decided: the nightly retrieval-eval baseline.
#
# Why the copy used to cost a round: the clause said "copy it into
# `backlog/data` and quote `wc -l -c` off the copy", and obeying it is a vault
# commit, which no code round's diff can contain — so it went to the owed list
# (#2289) and a vault round was opened for the copy anyway. `promotions.jsonl`
# has four `vault_land` events whose entire path list is one
# `backlog/data/nightly-*.json` plus the item that asked (#2685→#2954, #2935 for
# a `gate.json`), each closed `acceptance_source: round`.
#
# The seam every node below depends on: the autouse `isolated` fixture points
# `app.paths.VAULT_ROOT` at an empty NON-git `tmp_path/"vault"`. `_anchor_vault`
# additionally `git init`s that same directory, because a route that commits has
# to be tested against a tree that can commit — and against a temp one, because a
# node that resolved the vault at import time would run `git add` against
# `~/obsidian` instead (`promote.py:1208` records exactly that failure).
# ══════════════════════════════════════════════════════════════════════════


def _anchor_git(vault: Path, *args: str, input_bytes: str = "",
                timeout: int = 120) -> subprocess.CompletedProcess:
    """One git call, TEXT mode: a node comparing `rev-parse` output wants a string —
    bytes would interpolate as `b'9f1c'` into a rev-range and answer a question about
    nothing."""
    return subprocess.run(["git", "-C", str(vault), *args], input=input_bytes,
                          capture_output=True, text=True, timeout=timeout)


def _anchor_blob(vault: Path, sha: str, rel: str) -> bytes:
    """`git show <sha>:<path>` in BYTES, which is what `wc -c` measures.

    The route's own reader (`_blob_figure`) is binary for the same reason; decoding a
    blob to count it would be counting characters, not the bytes a reader gets from
    `git show` into a pipe.
    """
    r = subprocess.run(["git", "-C", str(vault), "show", f"{sha}:{rel}"],
                       capture_output=True, timeout=120)
    assert r.returncode == 0, r.stderr.decode()[:200]
    return r.stdout


def _anchor_vault(tmp_path: Path, monkeypatch=None) -> Path:
    """The isolated fixture's vault, made into a git tree with one commit.

    One commit first, so a node can tell "HEAD moved" from "HEAD exists": a route
    that reports a sha after a commit that silently failed is the failure this
    section's first node is about, and on a vault with no commits HEAD is the
    empty string either way.

    BOTH vault seams are pointed here, which is the part a node cannot skip. The copy
    resolves its directory through `app.paths.VAULT_ROOT` (the autouse `isolated`
    fixture already rebinds that), but the commit goes through
    `vault_round.land()`, which takes its tree from the module attribute
    `vault_round.VAULT` when it runs. Rebinding only the first would have the copy land
    in the fixture vault and the commit attempted in `~/obsidian`.
    """
    vault = tmp_path / "vault"
    if monkeypatch is not None:
        from scripts.automod import vault_round as VR
        monkeypatch.setattr(VR, "VAULT", vault)
    for k, v in (("user.email", "witness@test"), ("user.name", "witness")):
        _anchor_git(vault, "config", k, v)
    _anchor_git(vault, "init", "-q", "-b", "main")
    (vault / "backlog" / "data" / ".seed").write_bytes(b"")
    _anchor_git(vault, "add", "--", "backlog/data/.seed")
    _anchor_git(vault, "commit", "-q", "-m", "seed")
    return vault


def _anchor_baseline(tmp_path: Path, name: str = "nightly-20261024-20261024-060345.json",
                     root: str = "eval/baselines", body: str | None = None) -> Path:
    """A baseline where a baseline lives: under the data root, in no git tree.

    `git -C ~/lloyd-data rev-parse` exits 128 on the live box, which is the whole
    reason the guard fires on these files nightly. The body carries the fields the
    route quotes (`summary.overall`, and the four legs
    `scripts/eval_trend_stats.py` grades) so a figure quoted from the blob can be
    checked against a figure that means something.
    """
    d = tmp_path / "lloyd-data" / Path(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body if body is not None else json.dumps({
        "label": name, "ran_at": "2026-10-24T06:03:45+00:00",
        "rows": [{"q": "kg-maintenance-tasks", "hit": True}],
        "summary": {"overall": {
            "n_queries": 81,
            "entity_hit_rate": 0.5185185185185185,
            "doc_hit_rate": 0.4074074074074074,
            "mrr_doc": 0.3456789, "ndcg10": 0.3981234}},
    }, indent=2) + "\n", encoding="utf-8")
    return p


def _demand_sentence(artifact: str) -> str:
    """The demand as #2289/#2382/#2513 left it, spelled here so clause 2 can prove
    the untouched path is byte-identical and not merely similar."""
    return (f"The witness bytes have no history: copy `X` to `{artifact}` in the "
            f"vault (an extract reproducing the same numbers is fine) and re-derive "
            f"the quoted report from the committed bytes with "
            f"`{_rederive_expected(artifact)}` — that output is the figure the item "
            f"quotes.")


def _rederive_expected(artifact: str) -> str:
    return B._rederive_command(artifact, "json")


def _wc_from_disk(path: Path) -> str:
    """`wc -l -c < path`, which is what the demand tells a human to run.

    The redirection matters to nothing here and the pipe does to everything:
    `wc -l -c < f` prints two bare numbers where `wc -l -c f` prints a filename,
    and `_rederive_command` returns the redirection form so the quoted figure is
    reproducible byte for byte on a machine that has never seen this fixture.
    """
    with open(path, "rb") as fh:
        out = subprocess.run(["wc", "-l", "-c"], stdin=fh, capture_output=True,
                             text=True, timeout=60).stdout
    return " ".join(out.split()[:2])


def _wc_of(blob: bytes) -> str:
    """`wc -l -c` over bytes pulled out of `git show <sha>:<path>`.

    Deliberately the same invocation as `_wc_from_disk` with a different feed: the
    whole point of clause 1 is that the two feeds agree, so any difference in how
    they were measured would be a difference in the test, not in the code.
    """
    out = subprocess.run(["wc", "-l", "-c"], input=blob, capture_output=True,
                         timeout=60).stdout
    return " ".join(out.decode().split()[:2])


def test_an_archived_baseline_quotes_the_blob_and_leaves_no_copy_demand(tmp_path, monkeypatch):
    """Clause 1: the route archives the file, emits no demand, and its figure is
    the blob's — `wc -l -c < backlog/data/<name>` equals the same command over
    `git show <sha>:backlog/data/<name>`.

    Six things have to hold together for the round to stop being owed, and the node
    checks all six rather than the happy one:
      * the file lands WHOLE and byte-identical (`cmp`, via read_bytes equality);
      * the source is still there with the same bytes — no move, no truncate;
      * exactly ONE sha exists afterwards and it names exactly one path;
      * the figure in the note is the committed blob's, not the disk's;
      * the copy demand is gone from both destinations;
      * re-triaging the same item archives nothing a second time — otherwise the
        guard that stops booking rounds starts committing one copy per triage.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    src = _anchor_baseline(tmp_path)
    before = _anchor_git(vault, "rev-parse", "HEAD").stdout.strip()
    text = (f"Per `{src}`, summary.overall entity_hit_rate is 0.5185.")

    out = B.add_witness_artifact_clause([], text, route_to_owed=True, item_id=3218)
    clauses, owed = out

    assert clauses == [], "a graded clause came back where an archive should be"
    assert len(owed) == 1, owed
    assert "archived nothing" not in owed[0], owed[0]
    assert "no history" not in owed[0], "the copy demand is still being emitted"

    dst = vault / "backlog" / "data" / src.name
    assert dst.is_file(), owed[0]
    assert dst.read_bytes() == src.read_bytes(), "the copy is not byte-identical"
    assert src.is_file() and src.read_bytes(), "the source was moved or emptied"

    after = _anchor_git(vault, "rev-parse", "HEAD").stdout.strip()
    assert after and after != before, "no sha was created"
    assert len(_anchor_git(vault, "rev-list", f"{before}..{after}").stdout.split()) == 1, \
        "more than one commit for one archive"
    names = [ln for ln in _anchor_git(vault, "show", "--pretty=format:", "--name-only",
                                      after).stdout.splitlines() if ln.strip()]
    assert names == [f"backlog/data/{src.name}"], names

    blob = _anchor_blob(vault, after, f"backlog/data/{src.name}")
    assert _wc_of(blob) == _wc_from_disk(dst), (
        "the copy on disk and the committed blob disagree, so quoting either one "
        "is quoting a different document")
    quoted = re.search(r"`wc -l -c < [^`]+` -> `(\d+ \d+)`", owed[0])
    assert quoted, f"the note carries no re-derivable figure: {owed[0]}"
    assert quoted.group(1) == _wc_of(blob), (
        f"the figure the note tells a human to reproduce is not the blob's "
        f"{_wc_of(blob)}: {owed[0]}")
    assert f"`wc -l -c < backlog/data/{src.name}`" in owed[0], owed[0]
    assert f"at `{after}`" in owed[0], f"the note does not name the sha it quotes: {owed[0]}"
    for fig in ("n_queries=81", "entity_hit_rate=0.518519", "ndcg10=0.398123"):
        assert fig in owed[0], f"{fig} missing from the note: {owed[0]}"

    # Re-triage: the plain name is taken, so a dated sibling is what `_witness_artifact`
    # would hand out — and the route must read that as "already archived".
    out2 = B.add_witness_artifact_clause([], text, route_to_owed=True, item_id=3218)
    assert out2[0] == [] and out2[1] == [], out2
    assert _anchor_git(vault, "rev-parse", "HEAD").stdout.strip() == after, \
        "the second triage committed a second copy"


def test_the_vault_is_resolved_at_call_time_not_at_import(tmp_path, monkeypatch):
    """A node that cannot move the vault root is a node that runs `git add` against
    `~/obsidian` — the failure `promote.py:1208` records, and the constraint the
    autouse `isolated` fixture exists to satisfy.

    Proved by archiving into the fixture vault, moving `VAULT_ROOT` to a SECOND
    vault, and archiving a second baseline: the second copy must land in the
    second tree. An import-time binding would have put it in the first.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    first = _anchor_baseline(tmp_path, "nightly-20261022-20261022-060000.json")
    assert B.commit_anchor_witness(first, f"backlog/data/{first.name}")["ok"]
    assert (vault / "backlog" / "data" / first.name).is_file()

    other = tmp_path / "vault2"
    (other / "backlog" / "data").mkdir(parents=True)
    _anchor_git(other, "init", "-q", "-b", "main")
    for k, v in (("user.email", "w@test"), ("user.name", "w")):
        _anchor_git(other, "config", k, v)
    # `git add -- backlog/data` on an EMPTY directory stages nothing, and the seed
    # commit then fails with nothing to commit, leaving HEAD unborn — which `land`
    # reports as "vault HEAD is on 'HEAD'". The seed file is what gives the tree a HEAD.
    (other / "backlog" / "data" / "seed.json").write_text('{"seed": 1}\n')
    _anchor_git(other, "add", "--", "backlog/data/seed.json")
    c = _anchor_git(other, "commit", "-q", "-m", "seed")
    assert c.returncode == 0, c.stderr
    monkeypatch.setattr("app.paths.VAULT_ROOT", other)
    # Both seams again — the copy follows the first, the commit follows the second.
    from scripts.automod import vault_round as VR2
    monkeypatch.setattr(VR2, "VAULT", other)

    second = _anchor_baseline(tmp_path, "nightly-20261023-20261023-060000.json")
    res = B.commit_anchor_witness(second, f"backlog/data/{second.name}")
    assert res["ok"], res["note"]
    assert (other / "backlog" / "data" / second.name).is_file()
    assert not (vault / "backlog" / "data" / second.name).exists(), \
        "the second archive went to the tree the first one used: the root is bound"


def test_only_the_nightly_baseline_family_is_archived_every_other_witness_still_owed(tmp_path, monkeypatch):
    """Clause 2: the route is scoped to `nightly-*` under `eval/baselines/`, and
    for everything else the demand is emitted and routed exactly as before.

    Five witnesses in one call, chosen so each half of the family test is load-
    bearing on its own: a baseline under the right root (archived), the same root
    with a different basename, the right basename under the WRONG root, the right
    basename with the root spelled as a bare `baselines/` component, and the
    fixture's own reflection path. The four demands are compared to the exact
    sentence #2289/#2382/#2513 produce, so a paraphrase is a failure.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    base = _anchor_baseline(tmp_path)
    same_root = _anchor_baseline(tmp_path, "compaction-recall-20261024.json")
    wrong_root = _anchor_baseline(tmp_path, "nightly-20261024-bare.json",
                                  root="baselines")
    flat = _anchor_baseline(tmp_path, "nightly-20261024-flat.json", root=".")

    # One witness per call: `add_witness_artifact_clause` acts on the FIRST eligible
    # token and returns (#2382's one-demand-per-triage rule), so the family test drives
    # the route once per cited source rather than expecting one call to do four things.
    owed, clauses = [], []
    for p in (base, same_root, wrong_root, flat):
        out = B.add_witness_artifact_clause([], f"Numbers in `{p}`",
                                            route_to_owed=True, item_id=3218)
        clauses.extend(out[0])
        owed.extend(out[1])

    assert clauses == []
    assert (vault / "backlog" / "data" / base.name).is_file(), \
        "the baseline in the family was not archived"
    for p in (same_root, wrong_root, flat):
        assert not (vault / "backlog" / "data" / p.name).exists(), \
            f"{p} is outside the family and must not be copied by this route"
    demanded = " ".join(owed)
    for p in (same_root, wrong_root, flat):
        assert f"`backlog/data/{p.name}`" in demanded, \
            f"no demand for {p}: {owed}"
        assert any(s.startswith("The witness bytes have no history: copy ")
                   and f"backlog/data/{p.name}" in s for s in owed)
    assert len([s for s in owed if s.startswith("The witness bytes have no history")]) == 3
    assert len([s for s in owed if "archived nothing" in s or "archived the witness" in s]) == 1

    # The untouched destination: with route_to_owed=False a non-family witness is
    # still a GRADED clause, worded as it was before this round existed.
    out2 = B.add_witness_artifact_clause([], f"Numbers in `{same_root}`",
                                         item_id=3218)
    graded = out2[0] if isinstance(out2, tuple) else out2
    assert len(graded) == 1, out2
    assert graded[0].startswith("The witness bytes have no history: copy ")
    assert f"`{_rederive_expected(f'backlog/data/{same_root.name}')}`" in graded[0]


def _head_tree(vault: Path) -> str:
    return _anchor_git(vault, "rev-parse", "HEAD").stdout.strip()


def test_a_baseline_over_the_ceiling_is_refused_by_name_and_committed_nowhere(tmp_path, monkeypatch):
    """Clause 3, ceiling: over `WITNESS_MAX_BYTES` the route commits NOTHING and the
    note names the ceiling by NAME.

    Why the name and not a line number: the constant's line moved from `:1268` to
    `:1328` twice over (#2289 → #2513), and the item was written citing a number that
    had already moved. A note that cites `WITNESS_MAX_BYTES = 1,048,576` is checkable
    from a checkout of any vintage.

    The bytes are `WITNESS_MAX_BYTES + 1`, not "a big number", so the boundary is the
    one the constant states: at the ceiling the guard's own `_witness_within_size_bound`
    passes (`<=`), one byte over it does not.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    before = _head_tree(vault)
    src = _anchor_baseline(tmp_path, "nightly-20261024-fat.json",
                           body="x" * (B.WITNESS_MAX_BYTES + 1))
    res = B.commit_anchor_witness(src, "backlog/data/nightly-20261024-fat.json")
    assert res["ok"] is False and res["reason"] == "over_ceiling"
    assert res["sha"] == "" and res["wc"] == ""
    assert "WITNESS_MAX_BYTES" in res["note"], res["note"]
    assert f"{B.WITNESS_MAX_BYTES:,}" in res["note"], res["note"]
    assert src.is_file(), "a refusal removed the source it refused to copy"
    assert _head_tree(vault) == before, "a refusal committed a sha"
    assert not (vault / "backlog" / "data" / src.name).exists(), \
        "the refused bytes were left in the vault untracked"


def test_a_target_the_vault_ignores_is_refused_and_never_forced(tmp_path, monkeypatch):
    """Clause 3, ignore: `check-ignore -v` exiting 0 means the vault has DECIDED not to
    hold this path, and `-f` is not a workaround — it is the failure #3095's cousin.

    The `.gitignore` is committed rather than left dirty so the refusal is about the
    rule, not about a scratch file a later `git add -A` might sweep up.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    before = _head_tree(vault)
    (vault / ".gitignore").write_text("backlog/data/nightly-20261024-ignored.json\n")
    _anchor_git(vault, "add", "--", ".gitignore")
    _anchor_git(vault, "commit", "-q", "-m", "ignore one witness slot")
    head = _head_tree(vault)
    # Positive control on the setup itself: the `.gitignore` commit has to BE what HEAD is
    # now, or `head` below is a sha that predates the rule and the refusal that follows
    # could be for any reason. `check-ignore` reads the committed rules, not a working
    # file, so an uncommitted ignore would make this node green for the wrong reason.
    assert head and head != before, "the .gitignore commit did not land — nothing to refuse on"
    src = _anchor_baseline(tmp_path, "nightly-20261024-ignored.json")
    res = B.commit_anchor_witness(src, "backlog/data/nightly-20261024-ignored.json")
    assert res["ok"] is False and res["reason"] == "ignored"
    assert "check-ignore" in res["note"] and res["note"].strip()
    assert _head_tree(vault) == head, "an ignored target was committed anyway"
    assert not (vault / "backlog" / "data" / src.name).exists()


def test_a_basename_the_vault_already_holds_is_refused_not_overwritten(tmp_path, monkeypatch):
    """Clause 3, taken name (#2513): the vault holds `nightly-20261024-taken.json`
    from another item, and a second source with the same basename must be refused, not
    written over.

    #2513's whole finding is that the overwrite is the destructive case — #2512's round
    obeyed a literal `backlog/data/gate.json` demand and deleted #1883's witness, which
    is what turned main red. So this node asserts the SURVIVOR's bytes, not merely that
    HEAD did not move: a refusal that rewrote the file first and then reported a refusal
    would pass a HEAD-only check.
    """
    vault = _anchor_vault(tmp_path, monkeypatch)
    held = vault / "backlog" / "data" / "nightly-20261024-taken.json"
    held.write_text('{"mine": "the evidence another item reads"}\n')
    _anchor_git(vault, "add", "--", "backlog/data/nightly-20261024-taken.json")
    _anchor_git(vault, "commit", "-q", "-m", "another item's witness")
    before, kept = _head_tree(vault), held.read_bytes()
    src = _anchor_baseline(tmp_path, "nightly-20261024-taken.json")
    res = B.commit_anchor_witness(src, "backlog/data/nightly-20261024-taken.json")
    assert res["ok"] is False and res["reason"] == "taken"
    assert "already" in res["note"] and res["note"].strip()
    assert held.read_bytes() == kept, "the refusal overwrote the witness it refused onto"
    assert _head_tree(vault) == before


def test_the_sqlite_sidecar_pair_holds_a_removal_against_the_next_sweep(tmp_path):
    """#3230: the pair #2960 shipped let the next witness leak, and the pair #3230
    ships is what stops it — replayed end to end through the real sweep producer.

    `b625896b` ("nightly-reflection: pre-flight 2026-10-24 (unattributed dirty
    state)") put `backlog/data/kg.sqlite-wal` (0 B) and `backlog/data/kg.sqlite-shm`
    (32,768 B) into the vault index seven days after #2960 untracked its pair and
    opened the witness read-only. Nothing #2960 did was wrong; its rule pair matches
    `.db-wal`/`.db-shm` and its own vault comment names the `.sqlite` gap and leaves
    it open. The live-vault node in this file caught the leak exactly as designed —
    which is why the fix has to be measured as a *rule*, not as a state: a node that
    only asserts the index is clean today passes on the vault's current shape and
    tells nobody when the next extension leaks.

    Sequence, all four sidecars of both witnesses, and both halves run the real
    `scripts/util/vault-commit.sh` with no pathspec:

    1. under #2960's `.db`-only pair, the `kg.sqlite` pair is NOT matched —
       `check-ignore` exits 1 — and the producer commits both. That is `b625896b`,
       reproduced, and it is this node's control: without it, "the producer named
       neither sidecar" in step 3 would be indistinguishable from a producer that
       never commits anything.
    2. #3230's two lines are added and all four sidecars leave the index.
    3. SQLite puts the bytes back on disk (which is what any open does, `?mode=ro`
       included, and is why the code-side half could never have closed this) and the
       producer runs again. Its commit names none of them, the index holds no
       sidecar, and the tree is clean — present-and-ignored is the state the sweep
       used to eat.
    """
    repo = _witness_sweep_repo(tmp_path)
    _git_ok(repo, "config", "user.email", "nightly-reflection@lloyd.invalid")
    _git_ok(repo, "config", "user.name", "nightly-reflection")
    d = B.WITNESS_ARTIFACT_DIR
    kg_wal, kg_shm = f"{d}/kg.sqlite-wal", f"{d}/kg.sqlite-shm"
    all_four = [f"{d}/usage.db-wal", f"{d}/usage.db-shm", kg_wal, kg_shm]

    # (1) The state the vault was actually in when it leaked: #2960's pair, nothing
    # else. `_DB_ONLY_IGNORE_RULES` is that set spelled from the constant, so this
    # half moves if someone widens the pair here without widening the vault file.
    (repo / ".gitignore").write_text("\n".join(_DB_ONLY_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    # The witness the pair leaked beside. The fixture commits only `usage.db` (it is the
    # one #2960's owed note names), and the live vault carries five tracked `.sqlite`
    # witnesses — `kg.sqlite` is the one that grew the pair — so the replay adds it rather
    # than testing a sidecar with no store to belong to. The last assertion below is what
    # it is for: a rule wide enough to hide a witness from the sweep is the failure the
    # vault's own comment says a `*.db` rule would have caused, and it can only be caught
    # if a `.sqlite` witness is present to be hidden.
    (repo / d / "kg.sqlite").write_bytes(b"SQLite format 3\x00" + b"\0" * 65507)
    _git_ok(repo, "add", "--", ".gitignore", f"{d}/kg.sqlite")
    _git_ok(repo, "commit", "-qm", "the vault's ignore file as #2960 shipped it")
    (repo / kg_wal).write_bytes(b"")                # 0 B, exactly as found
    (repo / kg_shm).write_bytes(b"\0" * 32768)      # 32,768 B, exactly as found

    not_matched = _git(repo, "check-ignore", "--no-index", "--", kg_wal, kg_shm)
    assert not_matched.returncode == 1 and not_matched.stdout.strip() == "", (
        f"#2960's pair matched the `.sqlite` pair, which contradicts the leak this "
        f"node replays: {not_matched.stdout!r}")

    leaked = _real_pre_flight_sweep(repo, sidecar_refusal="off")
    assert leaked.returncode == 0, (
        f"the control sweep did not even run: {leaked.stderr[-400:]}")
    tracked = _git_ok(repo, "ls-files", "--", f"{d}/kg.sqlite-wal",
                      f"{d}/kg.sqlite-shm").split()
    assert sorted(tracked) == sorted([kg_wal, kg_shm]), (
        f"the control did NOT reproduce the leak, so nothing below proves anything: "
        f"index carries {tracked}")


    # (2) #3230's fix: the two lines, then the four paths leave the index. The
    # `.sqlite*` rules are inert until this point, so the pair above is what they
    # are being tested against.
    (repo / ".gitignore").write_text("\n".join(_SIDECAR_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    _git_ok(repo, "rm", "-q", "--cached", "--", *all_four)
    _git_ok(repo, "add", "--", ".gitignore")
    _git_ok(repo, "commit", "-qm", "untrack the sidecars and ship the sqlite pair")
    for p in all_four:                              # any open re-creates them
        (repo / p).write_bytes(b"")

    swept = _real_pre_flight_sweep(repo)
    assert swept.returncode == 0, (
        f"the sweep did not run over the fixed state: {swept.stderr[-400:]}")
    swept_out = swept.stdout + swept.stderr
    for p in all_four:
        assert p not in swept_out, (
            f"the next sweep wrote a sidecar into its own commit output again: {p}")
    after = _git_ok(repo, "ls-files", "--", f"{d}").split()
    assert not [p for p in after if _SIDECAR_RX.search(p)], (
        f"sidecars are back in the index after the fix: "
        f"{[p for p in after if _SIDECAR_RX.search(p)]}")
    assert f"{d}/kg.sqlite" in after and f"{d}/usage.db" in after, (
        f"the fix also hid a witness store from the sweep: {after}")
    dirty = _git_ok(repo, "status", "--porcelain").strip()
    assert dirty == "", (
        f"the four sidecars are on disk and the sweep left them unhandled: {dirty}")


def test_check_ignore_goes_silent_on_a_tracked_sidecar_without_no_index(tmp_path):
    """Why the vault node's rule probe passes `--no-index`, measured where a sidecar can
    actually be tracked — because the flag-less form is a weaker probe exactly when the
    thing it guards has gone wrong.

    `#2960`'s node pinned the shipped pair with `check-ignore -v` and no flag, and the
    comment there said it "exits 1 when the path is tracked again", as though that were
    the catch. It is the opposite: a path the index carries prints NO line and exits 1, so
    the moment a sidecar is re-committed — the precise failure every node in this file
    exists to catch — a flag-less rule probe reports "no rule matched", which is
    indistinguishable from the rule having been deleted. This is the same one-spelling
    blindness as #3230 itself, sitting in the file's own probe, and it is the reason the
    live-vault node and the scratch replay both pass `--no-index`.

    The demonstration needs `git add -f` on an ignored path, which the live vault must
    never see, so it runs in a scratch tree with the four shipped rules installed.
    """
    repo = _witness_sweep_repo(tmp_path)
    _git_ok(repo, "config", "user.email", "witness@lloyd.invalid")
    _git_ok(repo, "config", "user.name", "witness")
    shm = f"{B.WITNESS_ARTIFACT_DIR}/usage.db-shm"
    (repo / ".gitignore").write_text("\n".join(_SIDECAR_IGNORE_RULES) + "\n",
                                     encoding="utf-8")
    _git_ok(repo, "add", "--", ".gitignore")
    _git_ok(repo, "commit", "-qm", "the four shipped rules")
    (repo / shm).write_bytes(b"\0" * 32768)
    _git_ok(repo, "add", "-f", "--", shm)           # tracked AND ignored: the failure shape
    assert shm in _git_ok(repo, "ls-files", "--", B.WITNESS_ARTIFACT_DIR).split()

    flagless = _git(repo, "check-ignore", "-v", shm)
    assert flagless.returncode == 1 and flagless.stdout.strip() == "", (
        f"flag-less check-ignore answered for a tracked path (rc="
        f"{flagless.returncode}, out={flagless.stdout!r}), so the `--no-index` "
        "reasoning in the vault node is stale and the flag should go")

    named = _git_ok(repo, "check-ignore", "--no-index", "-v", shm)
    assert named.split("\t")[0].rsplit(":", 1)[-1] == "backlog/data/*.db-shm", (
        f"`--no-index` did not resolve a tracked, ignored path to its rule: {named!r}")


# ══ #3872: the committed-sibling check on the UNDER-bound whole-file demand ══════════
#
# #3175 taught the OVER-bound note — what triage emits for a witness past the 1 MiB
# ceiling, where a copy is refused on size — to ask the vault whether it already holds an
# extract of the cited source before ordering a new file. The under-bound demand, the one
# emitted for every witness that fits, never got that question: it orders
# `copy <src> to <day>.<item>-<src dir>-<name>` unconditionally. Because one round's
# `gate.json` is ONE file while every item quoting it gets a demand carrying ITS OWN item
# number, two item ids naming one report read as two free slots to `_artifact_taken`, and
# the vault ends holding identical bytes under two names — the #3161/#3396 near-miss.
# These nodes pin both sides of the new branch, its budget, its degradation, and the
# ceiling boundary that keeps it out of #3175's note.


def _unarchived_report(tmp_path: Path, body: str, *, round_dir: str = "SM_X",
                       name: str = "gate.json", under_ceiling: bool = True) -> Path:
    """A round's artifact where triage finds one: outside every repository, under size.

    Both properties are asserted because both select the branch. A file inside a git tree
    is answered by the "already covered by history" rule and gets no clause at all, and a
    file over `WITNESS_MAX_BYTES` takes #3175's note instead of the demand this section is
    about.
    """
    d = tmp_path / "rounds" / round_dir
    d.mkdir(parents=True, exist_ok=True)
    src = d / name
    src.write_text(body, encoding="utf-8")
    assert B.in_git_tree(src) is False, "fixture must sit outside every tree"
    if under_ceiling:
        assert src.stat().st_size <= B.WITNESS_MAX_BYTES, "fixture must be under the ceiling"
    return src


def _quoted_text(src: Path) -> str:
    """Item text that quotes a figure and names that witness — the clause's trigger."""
    return f"20 rungs in `{src}` and one of them is red."


def _sibling_demand(src: Path, *, item_id: int = 3872, clauses=None):
    """The whole-file demand for `src`, on the isolated fixture vault as left by the node."""
    out = B.add_witness_artifact_clause(list(clauses if clauses is not None else []),
                                        _quoted_text(src), item_id=item_id,
                                        route_to_owed=True)
    return out[1] if isinstance(out, tuple) else out


def _plain_demand(artifact: str, src: Path) -> str:
    """Today's whole-file demand, byte-for-byte, for `src` copied to `artifact`.

    Assembled from `_demand_sentence`, this file's own record of the wording
    #2289/#2382/#2513 left; the one substitution is the witness path, which that builder
    spells `X` because the fixtures it was written for all use `_witness`'s file.
    """
    return _demand_sentence(artifact).replace("`X`", f"`{src}`", 1)


def test_a_witness_the_vault_holds_an_extract_of_is_answered_from_that_copy(tmp_path):
    """Clause 1, on the fixture the item spells: the committed copy IS the demand.

    The vault holds `backlog/data/2026-10-22.3162-SM_X-gate.json`, byte-identical to the
    cited `…/rounds/SM_X/gate.json`, published under item #3162's number. The bare
    `backlog/data/gate.json` slot is in the fixture too and is load-bearing:
    `_witness_name_must_be_dated` answers False for a basename as ordinary as `gate.json`,
    so with no taken slot the demand would name the BARE path and this node would be
    pinning a branch no real `gate.json` demand takes — production reaches the dated form
    only because the live vault holds #1883's pinned witness. What changes is the demand
    and nothing else: it points at the bytes already committed, asks for the figure from
    them, and orders no fresh `<day>.3872-SM_X-gate.json`.
    """
    src = _unarchived_report(tmp_path, json.dumps(
        {"rungs": [{"name": "tests", "ok": True} for _ in range(20)]}) + "\n")
    _vault_witness(tmp_path, "gate.json", '{"pinned_by": 1883}\n')
    _vault_witness(tmp_path, "2026-10-22.3162-SM_X-gate.json",
                   src.read_text(encoding="utf-8"))
    assert B._committed_witness_siblings(str(src)) == 1, (
        "fixture: the vault does not hold an extract of the cited source")

    owed = _sibling_demand(src)
    assert len(owed) == 1, owed
    text = owed[0]
    assert text.startswith("The witness bytes have no history:"), text
    assert "already commits a copy" in text, text
    assert "`backlog/data/2026-10-22.3162-SM_X-gate.json`" in text, text
    assert "only if" in text, text
    assert f"`{src}`" not in text, f"a copy of the source is still ordered: {text}"
    dated = B._witness_artifact(src, B.WITNESS_ARTIFACT_DIR, item_id=3872)
    assert dated not in text, f"a second copy under this item's number is booked: {text}"


def test_a_witness_with_no_committed_extract_still_gets_exactly_todays_demand(tmp_path):
    """Clause 2: the no-sibling branch is byte-for-byte the sentence on record.

    The same item, the same witness, one difference — the vault holds the bare `gate.json`
    slot and no extract of THIS source. The demand must equal the string `_demand_sentence`
    records, not a paraphrase of it: #3218's family node counts exactly three demands
    STARTING with that sentence and the file's first node compares against it verbatim, so
    a wording drift here would fail two nodes that have nothing to do with #3872. What this
    node is really guarding is the subtler failure — a never-archived witness losing its
    demand to a probe added for the other case.
    """
    src = _unarchived_report(tmp_path, json.dumps(
        {"rungs": [{"name": "tests", "ok": True} for _ in range(20)]}) + "\n")
    _vault_witness(tmp_path, "gate.json", '{"pinned_by": 1883}\n')
    assert B._committed_witness_siblings(str(src)) == 0, "fixture: no extract exists"
    artifact = B._witness_artifact(src, B.WITNESS_ARTIFACT_DIR, item_id=3872)

    owed = _sibling_demand(src)
    assert owed[0] == _plain_demand(artifact, src), owed[0]


def test_the_re_aimed_demand_ends_on_the_committed_copy_inside_the_clause_budget(
        tmp_path):
    """Clause 3: the command at the end runs against the committed bytes, and the whole
    sentence still fits `CLAUSE_MAX_CHARS`.

    Stressed at the real system's longest spelling rather than the short fixture's: round
    dir `SM_20261103_111612`, sibling published under #3731, and a pytest tmp path longer
    than `~/.local/state/lloyd-automod` — so the source absolute path, which this clause
    no longer prints, is the length the 410-character real-vault measurement had room for.
    `clean_clauses` truncates at 600 and the cut lands on the tail, which is where the
    conditional permitting a NEW file lives: a truncated clause would read as an
    unconditional "re-derive and stop", the one instruction that cannot be satisfied.
    """
    src = _unarchived_report(tmp_path, json.dumps(
        {"rungs": [{"name": n, "ok": True} for n in
                   ["preflight", "vet", "static", "tests", "review"] * 4]}) + "\n",
        round_dir="SM_20261103_111612")
    committed = "backlog/data/2026-11-03.3731-SM_20261103_111612-gate.json"
    _vault_witness(tmp_path, "gate.json", '{"pinned_by": 1883}\n')
    _vault_witness(tmp_path, "2026-11-03.3731-SM_20261103_111612-gate.json",
                   src.read_text(encoding="utf-8"))
    assert B._committed_witness_siblings(str(src)) == 1, "fixture: no extract"

    owed = _sibling_demand(src, item_id=3731)
    text = owed[0]
    assert text.endswith(f"`wc -l -c < {committed}`"), text[-120:]
    assert len(text) <= B.CLAUSE_MAX_CHARS, (len(text), text)
    assert B.clean_clauses([text]) == [text], "clean_clauses altered the demand"


def test_a_vault_root_that_is_not_a_directory_yields_the_ordinary_demand(tmp_path,
                                                                        monkeypatch):
    """Clause 4: the probe degrades and the demand does not (#2513/#3175's shape).

    `app.paths.VAULT_ROOT` aimed at a plain FILE is the degradation case: walking a path
    that is not a directory must answer "the vault holds nothing" rather than raise,
    because the clause builder is called unguarded and an exception there would take the
    whole triage pass down, not this clause with it. The surviving demand is the one an
    EMPTY vault produces, so the failure shows up as a missing pointer and never as a
    missing witness.
    """
    src = _unarchived_report(tmp_path, json.dumps(
        {"rungs": [{"name": "tests", "ok": True} for _ in range(20)]}) + "\n")
    _vault_witness(tmp_path, "gate.json", '{"pinned_by": 1883}\n')
    _vault_witness(tmp_path, "2026-10-22.3162-SM_X-gate.json",
                   src.read_text(encoding="utf-8"))
    assert "only if" in _sibling_demand(src)[0], "fixture: the pointer is not emitted"

    not_a_dir = tmp_path / "not-a-directory"
    not_a_dir.write_text("a file where a vault should be\n", encoding="utf-8")
    monkeypatch.setattr("app.paths.VAULT_ROOT", not_a_dir)
    assert B._committed_witness_siblings(str(src)) == 0, "the probe must answer 0"
    # The expectation is computed UNDER the degraded root, not carried over from the
    # healthy one: `_artifact_taken` reads the same vault the probe does, so with the root
    # unreadable the bare `gate.json` slot it took into account above is invisible too and
    # the name falls back to the plain basename — which is exactly what an EMPTY vault
    # yields, and the point of the node is that both probes degrade together. A demand
    # still naming the dated slot would mean one of the two read a vault the other could
    # not see, which is a torn read, not a degradation.
    artifact = B._witness_artifact(src, B.WITNESS_ARTIFACT_DIR, item_id=3872)
    assert artifact == "backlog/data/gate.json", artifact
    owed = _sibling_demand(src)
    assert owed[0] == _plain_demand(artifact, src), owed[0]


def test_the_under_bound_branch_never_rewrites_the_over_bound_note(tmp_path):
    """Clause 5's boundary, pinned where the two branches could be confused: the ceiling.

    The three #3175 nodes the item names cover that note's WORDING; this one covers the
    dispatch. The size guard at the head of the whole-file branch runs first, and a
    sibling check added below it must not pull an over-ceiling witness into a copy demand
    its own note forbids — a copy of those bytes is refused on size, so a clause ordering
    one would be a demand the round cannot satisfy. `WITNESS_MAX_BYTES + 1` is the
    boundary that guard states, so the fixture sits one byte past it.
    """
    src = _unarchived_report(tmp_path, "x" * (B.WITNESS_MAX_BYTES + 1),
                             name="metrics.jsonl", under_ceiling=False)
    _vault_witness(tmp_path, "metrics.jsonl", '{"pinned_by": 1883}\n')
    _vault_witness(tmp_path, "2026-10-22.3162-SM_X-metrics.jsonl", '{"extract": 1}\n')
    assert B._committed_witness_siblings(str(src)) == 1, "fixture: no extract"

    owed = _sibling_demand(src)
    text = owed[0]
    assert not text.startswith("The witness bytes have no history"), text
    assert "over the WITNESS_MAX_BYTES" in text, text
    # #3175's note names the FAMILY GLOB and the count it found, not one committed name:
    # `Measure the 1 committed extract under `backlog/data/*-SM_X-metrics.jsonl``. That
    # count is the probe's, so this also pins that the over-bound arm still consults it.
    assert "backlog/data/*-SM_X-metrics.jsonl" in text, text
    assert "1 committed extract" in text, text


# --------------------------------------------------------------------------- #
# #3894: the read-instant cap — "the subset that reproduces the figure the item
# quotes" is only well-defined on a store that stopped moving.
#
# The exhibited store is the board-steward witness: `judgement_aggregate()` in
# workers/dispatch_watch.py reads `runs` through `list_runs_joined()` in
# workers/queue.py, which filters `r.completed_at >= ?` and has no upper bound anywhere
# in it, while the caller builds `since` FROM the read instant over
# `JUDGEMENT_WINDOW_DAYS` days. One command read at now / +3d / +7d over
# `/home/alansrobotlab/lloyd-data/workers.db` returned 163 / 107 / 0 ticks and rates
# 0.8414 / 0.8537 / None, and the same command at the default 30-day cut returns 1020
# ticks, 446 judged, 0.7803 — which is #3602's third drift value (406 → 407 → 446).
# So an uncapped cut re-run after a reading cannot reproduce that reading: it gains the
# rows that landed since and loses the pruned tail. #3894 names the bound in the demand
# itself: `as at the reading`.
# --------------------------------------------------------------------------- #

_CAP = "as at the reading"
#: The roomy lead #3894 spent to pay for the cap, and the retired reading it replaces.
_RETIRED_ROOMY_LEAD = "on what this rule may demand"
#: The binding shape: the emitted `workers.db` note measured 595 of `CLAUSE_MAX_CHARS`
#: before the cap and 598 after it. Both are re-derived below, not quoted.
_BINDING_STORE = "/home/alansrobotlab/lloyd-data/workers.db"
_BINDING_ITEM = 3894


def _binding_shape(tmp_path: Path, siblings=29):
    """The note that binds the budget: `workers.db` spelled the way a real demand
    spells it, with the sibling count the live vault carried on 2026-11-07, in the
    isolated temporary vault.

    Not the live vault: `tests/test_witness_artifact_clause.py`'s `isolated` fixture
    points `app.paths.VAULT_ROOT` at a temporary tree precisely so that an unrelated
    commit into `backlog/data/` cannot move these expectations, and the count is the
    only thing here that a live read would smuggle in. The store path stays absolute
    because that is what makes the note long: the `~/lloyd-data` spelling is 16
    characters shorter and stops binding.
    """
    _vault_witness(tmp_path, "workers.db", body="x")
    for i in range(siblings):
        _vault_witness(tmp_path, f"2026-09-{(i % 28) + 1:02d}.{3000 + i}"
                                 f"-lloyd-data-workers.db", body="x")
    assert B._committed_witness_siblings(_BINDING_STORE) == siblings, (
        f"fixture: the sibling count the note is measured against is not {siblings}")
    art = B._witness_artifact(_BINDING_STORE, item_id=_BINDING_ITEM)
    assert art != "backlog/data/workers.db", (
        "fixture: the free slot is open, so the artifact is 27 characters shorter than "
        "the live demand and this shape stops binding — the live vault holds a free "
        "`backlog/data/workers.db`, which is why the demand must name a dated sibling")
    return B._over_bound_extract_demand(_BINDING_STORE, item_id=_BINDING_ITEM)


def test_the_roomy_extract_demand_bounds_the_subset_at_the_reading():
    """#3894 clause 1: the roomy note says the cut is bounded above at the instant the
    quoted figure was measured, and keeps the two halves of its demand sentence.

    `~/.cache/qmd/index.sqlite` with nothing committed is the roomy case every sibling
    node already uses. The cap goes INSIDE the demand — after `reproduces the figure
    the item quotes`, before the em-dash that closes it — because that is the clause
    the bound governs: which subset. It cannot go at the end, where `clean_clauses`
    would cut it first, and it cannot go near the command, which reads committed bytes
    and is time-invariant.
    """
    note = B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")
    assert "subset" in note, note
    assert "reproduces the figure the item quotes" in note, note
    assert _CAP in note, f"the roomy demand still orders an uncapped cut: {note}"
    assert (note.index("reproduces the figure the item quotes")
            < note.index(_CAP) < note.index("committed to")), (
        f"the cap is not inside the subset clause it bounds: {note}")


def test_the_compact_extract_demand_carries_the_same_cap_and_no_roomy_clause():
    """#3894 clause 2: the compact note carries the same bound and still never says
    `committed to`, so which form is chosen is unchanged by the cap.

    The form choice is a budget decision, and the cap had to be affordable in BOTH
    forms: a cap that only the roomy sentence could carry would leave the exact paths
    that need it most — the long, over-bound, sibling-heavy ones — uncapped. A store
    name long enough to force the compact form with nothing committed is the cheapest
    way to reach that form, and it is the same shape
    `test_the_capped_over_bound_note_fits_every_form_and_the_cap_is_in_all_of_them`
    walks.
    """
    note = B._over_bound_extract_demand(
        "~/lloyd-data/_pipeline/reflection/"
        "a-quite-long-live-store-name-that-keeps-going.sqlite")
    assert "committed to" not in note, (
        f"the compact form gained the roomy clause: {note}")
    assert _CAP in note, f"the compact demand still orders an uncapped cut: {note}"
    assert "reproducing the quoted figure" in note, note
    assert note.index(_CAP) < note.index("proved by"), (
        f"the cap moved past the command it must not be read as bounding: {note}")
    assert "byte ceiling" in note and "do not order it whole" in note, note


def test_the_cap_and_the_sibling_pointer_and_the_closing_all_survive_together(
        tmp_path):
    """#3894 clause 3: at the longest shape, where the compact form is chosen, one
    note carries the cap, the #3175 pointer and #2382's closing sentence, none of them
    cut.

    This is the shape that binds: the emitted note is the store path, the ceiling, the
    artifact, a 214-character re-derive command and a 184-character pointer tail. The
    cap cannot be bought by shortening any of those four — each is a mandatory half —
    so it was bought from the roomy lead, and this node is where that trade is checked
    rather than assumed. Order matters as much as presence: the pointer's glob and the
    closing words are the LAST thing in the note, so a cap that pushed anything past
    the cut would take the fallback with it, which is the failure #2382 rules against.
    """
    note = _binding_shape(tmp_path)
    assert "committed to" not in note, (
        f"the binding shape stopped taking the compact form: {note}")
    assert _CAP in note, f"no bound at the shape that needs it most: {note}"
    assert "Measure the 29 committed extracts under" in note, note
    assert "`backlog/data/*-lloyd-data-workers.db`" in note, note
    assert note.endswith("else say so rather than ordering the store."), note
    assert note.index(_CAP) < note.index("Measure the 29 committed extracts"), (
        f"the cap is after the pointer, so it bounds the wrong clause: {note}")
    assert B.clean_clauses([note]) == [note], (
        f"the truncator cut something: {len(note)} chars")


def test_the_cap_bought_from_the_roomy_lead_and_fits_every_probed_note(tmp_path):
    """#3894 clause 4: every probed note stays inside `CLAUSE_MAX_CHARS` with the cap
    in it, and the characters came from the roomy lead rather than from the tail.

    Two measurements, both re-derived here rather than quoted from the item, and each
    is an arithmetic question about the emitted note rather than a grep. (1) The cap
    could not be APPENDED to the binding note: that note measures 598 now, the cap
    costs 18 characters (` as at the reading`), and the note #3894 was filed against
    measured 595 with 5 of headroom — so 598 + 18 is over by 16 and the emitter's own
    ladder answers an over-budget note by DROPPING the sibling pointer, buying #3894
    with #3175. (2) The roomy lead had to be the currency: restoring
    `on what this rule may demand` to the 590-character roomy note is 619, over by 19,
    so the lead and the cap cannot both be afforded at any shape. That is what
    "displaces existing wording, never appended" means, and it is checkable from the
    emitted strings alone.
    """
    binding = _binding_shape(tmp_path)
    assert len(binding) <= B.CLAUSE_MAX_CHARS, (
        f"the capped note is {len(binding)} chars over {B.CLAUSE_MAX_CHARS}")
    assert len(binding) == 598, (
        f"the binding note moved to {len(binding)} characters, so the arithmetic below "
        "needs re-reading before it can be trusted")
    assert len(binding) + len(f" {_CAP}") > B.CLAUSE_MAX_CHARS, (
        f"the cap could have been appended ({len(binding)} + {len(_CAP) + 1} <= "
        f"{B.CLAUSE_MAX_CHARS}), so the trade this node is about was not the only way "
        "to pay for it")
    roomy = B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")
    assert len(roomy) == 590, (
        f"the roomy note moved to {len(roomy)} characters, so the arithmetic below "
        "needs re-reading before it can be trusted")
    assert len(roomy) + len(f" {_RETIRED_ROOMY_LEAD}") > B.CLAUSE_MAX_CHARS, (
        f"the roomy lead and the cap could both be afforded "
        f"({len(roomy)} + {len(_RETIRED_ROOMY_LEAD)} <= {B.CLAUSE_MAX_CHARS}), so the "
        "lead was not spendable currency and dropping it was not the trade")
    for shape in ("~/.cache/qmd/index.sqlite",
                  "~/lloyd-data/workers.db",
                  "~/lloyd-data/_pipeline/reflection/iv-metrics.jsonl",
                  "~/lloyd-data/_pipeline/reflection/"
                  "a-quite-long-live-store-name-that-keeps-going.sqlite",
                  "~/.local/state/lloyd-request-manifests/manifests/"
                  "2026-09-30-deeply-nested-request-manifest-export.ndjson"):
        note = B._over_bound_extract_demand(shape)
        assert len(note) <= B.CLAUSE_MAX_CHARS, f"{shape}: {len(note)} chars"
        assert B.clean_clauses([note]) == [note], f"{shape} was truncated"
        assert _CAP in note, f"{shape}: a form reached without the cap: {note}"
    roomy = B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")
    assert _RETIRED_ROOMY_LEAD not in roomy, (
        f"the cap was appended on top of the roomy lead, not traded for it: {roomy}")


def test_capping_the_cut_left_the_fallback_last_and_the_roomy_discriminator_intact(
        tmp_path):
    """#3894 clause 5: #2382's fallback is still the LAST sentence of both forms, the
    pointer tail included, and the roomy discriminator still appears where it does now.

    `test_the_sibling_pointer_is_bought_within_the_note_budget_and_never_by_truncation`
    walks this over four shapes with two committed extracts; this node walks the same
    property over the shape the cap was bought for (29 extracts, dated artifact, the
    `workers.db` spelling) so the two clauses are graded against the binding budget and
    not only against a comfortable one. The roomy discriminator is re-checked because
    the cap had to be paid for out of the same lead it sits in, and `committed to
    `backlog/data/index.sqlite`` is the string the rest of this file reads as "this is
    the roomy form".
    """
    roomy = B._over_bound_extract_demand("~/.cache/qmd/index.sqlite")
    assert "committed to `backlog/data/index.sqlite`" in roomy, roomy
    assert roomy.rstrip(".").endswith("rather than ordering the store"), roomy
    pointed = _binding_shape(tmp_path)
    assert pointed.endswith("else say so rather than ordering the store."), pointed
    long_and_empty = B._over_bound_extract_demand(
        "~/lloyd-data/_pipeline/reflection/"
        "a-quite-long-live-store-name-that-keeps-going.sqlite")
    assert long_and_empty.rstrip(".").endswith("rather than ordering the store"), (
        long_and_empty)
    for note in (roomy, pointed, long_and_empty):
        assert note.count("rather than ordering the store") == 1, (
            f"the closing sentence appears twice, so the last one is not the fallback: "
            f"{note}")


# --------------------------------------------------------------------------- #
# #3942: a demanded witness path has to survive the demand-to-publish drift.  #
# --------------------------------------------------------------------------- #
#
# `_over_bound_extract_demand` stamped its destination with `now_stamp()[:10]` — the
# DAY OF TRIAGE — while the bytes a round later cuts land on whatever day that round
# runs. #3547's triage demanded `backlog/data/2026-10-29.3547-lloyd-data-workers.db` and
# the vault holds only `2026-11-06.3547-lloyd-data-workers.db`; a vault scan at triage
# counted 170 demanded paths that never existed across 151 items, 17 of them the same
# item's artifact under a different day (#3280, #3308, #3365, #3375, #3418, #3447,
# #3461, #3518, #3547, #3549, #3607, #3619, #3643, #3684, #3726). The note was
# self-contradicting at the same time: it ordered a date-today file while 30 extracts of
# that store sat in `backlog/data/`, in the same breath as "Measure the 30 committed
# extracts … first; publish a new file only if none reproduces the figure". A round that
# obeyed the second half left the demanded path absent forever — which is how a published
# witness reads as missing. The fix re-aims the destination at the newest committed
# sibling of the same source; the under-bound whole-file demand was given this by #3872
# and is not touched here, including its `sibs[0]` (oldest) choice.

#: The day the emitter is pinned to in this section, so "a date-today name" is literal
#: and its absence is checkable rather than rhetorical.
_STAMP_3942 = "2026-11-08T09:00:00"


def _family_store(tmp_path: Path, rel: str = "lloyd-data/workers.db",
                  family: tuple[str, ...] = ("2026-10-29.3547",
                                             "2026-11-06.3607")):
    """An over-ceiling store plus the extracts the vault already commits of it.

    The family is the drift itself, taken from the exhibited case: a demand dated
    `2026-10-29.3547-…` whose bytes were published on a later day. The store is laid at
    `~/state/<rel>` and its siblings named for `lloyd-data` — the parent-directory tag
    `_witness_tag` reads off the REAL layout — so the family the emitter finds is the one
    written here and not a fixture artefact. The bare `workers.db` slot is seeded as
    taken exactly as the live vault has it, because that is what pushes the fresh name
    into the dated form this item is about: with the slot free, `_witness_artifact`
    returns `backlog/data/workers.db` and the phantom this fixture must reproduce would
    never appear. Returns the store path and the FAMILY basenames in date order (the day
    prefix makes lexicographic order chronological), the bare slot excluded — it is not
    an extract of a day and `_committed_witness_sibling_names` does not count it.
    """
    d = tmp_path / "state" / Path(rel).parent
    d.mkdir(parents=True, exist_ok=True)
    store = d / Path(rel).name
    store.write_bytes(b'{"row": 1}\n' * (B.WITNESS_MAX_BYTES // 10 + 1))
    assert store.stat().st_size > B.WITNESS_MAX_BYTES, "the fixture is over the bound"
    assert not B.in_git_tree(store), "only the temp vault holds the family here"
    _vault_witness(tmp_path, Path(rel).name, body="x")
    names = [f"{stem}-{Path(rel).parent.name}-{Path(rel).name}" for stem in family]
    for name in names:
        _vault_witness(tmp_path, name, body="x")
    art = B._witness_artifact(store, item_id=3942)
    assert art != f"backlog/data/{Path(rel).name}", (
        f"fixture: the free slot is open, so the fresh name is {art} and no date-today "
        "phantom can be emitted here")
    return store, sorted(names)


def _demanded_paths(text: str) -> "list[str]":
    """Every concrete `backlog/data/…` path a note points at, globs and counts excluded.

    Both places the destination is written are read. The roomy form quotes it in the
    sentence ("… committed to `backlog/data/…`"); the compact form puts it ONLY inside the
    re-derive command's `a='…'`, which is why a backtick-delimited scan would report the
    compact note as naming nothing and a node that asserted on that scan would be
    measuring its own regex rather than the demand.
    """
    return [m for m in re.findall(r"backlog/data/[^\s`'\",;]+", text) if "*" not in m]


def test_an_over_bound_demand_names_the_extract_the_vault_already_commits(tmp_path,
                                                                         isolated,
                                                                         monkeypatch):
    """#3942 clause 1: with a committed family the demand points at bytes that exist.

    Before the change the same call named `backlog/data/2026-11-08.3942-lloyd-data-
    workers.db` — a name the vault would hold only if a round published on the triage day
    — while both extracts of that store sat under their own days. The demanded path is
    now one of those committed basenames, the `proved by` command reads that same path,
    no date-today `<today>.<item_id>-…` string survives anywhere in the note, and nothing
    already committed was renamed (the harm being avoided is a MISSING witness, so a
    demand that re-aims by MOVING bytes would be a worse bug than the one it fixes).
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, family = _family_store(tmp_path)
    newest = family[-1]
    vdir = tmp_path / "vault" / "backlog" / "data"
    before = {p.name: p.read_bytes() for p in vdir.iterdir()}

    note = B._over_bound_extract_demand(store, item_id=3942)
    assert set(_demanded_paths(note)) == {f"{B.WITNESS_ARTIFACT_DIR}/{newest}"}, (
        f"the demand does not point at the newest committed extract {newest}: {note}")
    assert all((vdir / Path(p).name).is_file() for p in _demanded_paths(note)), (
        f"the demanded path is not on disk: {note}")
    assert f"{_STAMP_3942[:10]}.3942-" not in note, (
        f"a date-today phantom name is still in the note: {note}")
    assert f"a='{B.WITNESS_ARTIFACT_DIR}/{newest}'" in note, (
        f"the re-derive command does not read the committed bytes: {note}")
    assert {p.name: p.read_bytes() for p in vdir.iterdir()} == before, (
        "a committed extract was renamed or rewritten to make the demand true")


def test_the_sibling_named_is_the_newest_one_and_the_note_is_byte_stable(tmp_path,
                                                                        isolated,
                                                                        monkeypatch):
    """#3942 clause 2: of the committed extracts the note names the most recent, and
    asking the same question twice gives the same bytes.

    Newest, not oldest: the note asks for the figure "as at the reading" (#3894), and the
    snapshot closest to now is the one whose rows a quoted figure most likely reproduces.
    The family is written in age order, so a fixture that only checked "a committed name
    appears" would pass on first-written or oldest too — this node adds a LATER extract
    and requires the destination to move, which is what separates the two. #3872's
    under-bound demand deliberately keeps `sibs[0]`; the two branches are not harmonised.
    Byte-stability is the other half: a re-triage that re-emitted a different destination
    each run could never be satisfied by publishing anything.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, family = _family_store(tmp_path)
    assert family == ["2026-10-29.3547-lloyd-data-workers.db",
                      "2026-11-06.3607-lloyd-data-workers.db"], family

    note = B._over_bound_extract_demand(store, item_id=3942)
    assert set(_demanded_paths(note)) == {"backlog/data/2026-11-06.3607-lloyd-data-workers.db"}, (
        f"the demand did not name the newest of {family}: {note}")

    later = _vault_witness(tmp_path, "2026-11-07.3701-lloyd-data-workers.db", body="x")
    assert B._committed_witness_sibling_names(store)[-1] == later.name, (
        "the probe's newest sibling is not the name this node calls newest")
    again = B._over_bound_extract_demand(store, item_id=3942)
    assert set(_demanded_paths(again)) == {"backlog/data/2026-11-07.3701-lloyd-data-workers.db"}, (
        f"adding a later extract did not move the destination: {again}")
    assert B._over_bound_extract_demand(store, item_id=3942) == again, (
        "two calls for one item and one store returned different bytes")


def test_an_over_bound_demand_with_no_committed_extract_names_a_fresh_day(tmp_path,
                                                                         isolated,
                                                                         monkeypatch):
    """#3942 clause 3: with nothing committed the branch is untouched — a fresh dated
    destination, and the `proved by` command reads that same fresh path.

    With no family the fresh dated name is the CORRECT answer, because the round that
    obeys writes its bytes to exactly that path; this is also why the item's second
    proposal — resolve the command's path "through that glob" when no family exists — was
    dropped rather than built: with no family the glob matches zero files, so it could
    only teach the command to glob a hole. The name comes from `_witness_artifact`, the
    emitter's own no-sibling rule, so this node pins behaviour that is unchanged rather
    than pinning a string this round happens to like.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, family = _family_store(tmp_path)
    vdir = tmp_path / "vault" / "backlog" / "data"
    for name in family:
        (vdir / name).unlink()
    assert B._committed_witness_sibling_names(store) == [], (
        "the fixture still holds a committed family")
    art = B._witness_artifact(store, item_id=3942)
    assert art == "backlog/data/2026-11-08.3942-lloyd-data-workers.db", art

    note = B._over_bound_extract_demand(store, item_id=3942)
    assert set(_demanded_paths(note)) == {art}, (
        f"the no-family demand stopped naming a fresh dated destination: {note}")
    assert f"a='{art}'" in note, f"the command reads another path: {note}"
    assert "Measure the" not in note and "`backlog/data/*" not in note, (
        f"the no-family note grew a sibling pointer: {note}")


def test_the_sibling_swap_is_in_place_and_costs_the_note_no_characters(tmp_path,
                                                                       isolated):
    """#3942 clause 4: at the spelling that binds the budget, re-aiming buys nothing and
    costs nothing — the pointer tail, the glob and the closing sentence survive at the
    same 598 characters.

    `_binding_shape` is this file's longest emitted note (the absolute
    `/home/alansrobotlab/lloyd-data/workers.db` spelling, 29 committed extracts, a
    214-character re-derive command): 598 of `CLAUSE_MAX_CHARS = 600`, so the destination
    swap has TWO characters of room and cannot afford a sentence appended about the
    reuse — `clean_clauses` truncates from the END, which is where #3175's pointer and
    #2382's fallback live. Day and item id are fixed-width in both spellings, and the node
    asserts that equality instead of trusting it: a five-digit item id in the committed
    family would make the swap cost a character, and this note would then be the one that
    truncates its own fallback.
    """
    note = _binding_shape(tmp_path)
    family = sorted(p.name for p in (tmp_path / "vault" / "backlog" / "data").iterdir()
                    if p.name.endswith("-lloyd-data-workers.db"))
    assert len(family) == 29, family
    assert set(_demanded_paths(note)) == {f"{B.WITNESS_ARTIFACT_DIR}/{family[-1]}"}, (
        f"the binding note names something other than its newest extract: {note}")
    assert "`backlog/data/*-lloyd-data-workers.db`" in note, note
    assert f"Measure the {len(family)} committed extracts under" in note, note
    assert "publish a new file only if none reproduces the figure" in note, note
    assert note.endswith("else say so rather than ordering the store."), note
    fresh = B._witness_artifact(_BINDING_STORE, item_id=_BINDING_ITEM)
    assert len(f"{B.WITNESS_ARTIFACT_DIR}/{family[-1]}") == len(fresh), (
        f"the swap changed the destination's length ({fresh} → {family[-1]}), so the "
        "note pays for it out of its 2 characters of headroom")
    assert len(note) == 598, (
        f"the binding note moved from 598 to {len(note)} characters")
    assert len(note) <= B.CLAUSE_MAX_CHARS, note
    assert B.clean_clauses([note]) == [note], (
        f"the truncator cut something: {len(note)} chars")


def test_the_owed_entry_a_triage_publishes_demands_a_path_that_exists(tmp_path,
                                                                     isolated,
                                                                     monkeypatch):
    """#3942's seam: the string that matters is the one `record_verdict` writes into an
    item's owed list and a LATER round obeys, in another process, days later.

    So this drives the real producer — `add_witness_artifact_clause` on the owed route
    over body text citing an over-ceiling store — and checks the published entry against
    the vault directory the bytes were actually committed to: every concrete destination
    it names is a file that is on disk right now. A builder-level node cannot show this,
    because the builder's text only becomes a demand once the producer has routed it, and
    the producer is also where a second emitter could re-introduce the date-today name
    without touching the builder at all.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, family = _family_store(tmp_path)
    newest = family[-1]
    clauses, owed = B.add_witness_artifact_clause(
        list(_AUTHORED), _BODY_1869.format(witness=store), route_to_owed=True,
        item_id=3942)
    assert clauses == list(_AUTHORED), f"the authored clauses were edited: {clauses}"
    assert len(owed) == 1, f"the over-bound store emitted {len(owed)} demands: {owed}"
    demanded = _demanded_paths(owed[0])
    assert demanded, f"the demand names no concrete destination: {owed[0]}"
    missing = [p for p in demanded if not (tmp_path / "vault" / p).is_file()]
    assert not missing, (
        f"the owed entry demands bytes nobody was told to write: {missing}")
    assert set(demanded) == {f"{B.WITNESS_ARTIFACT_DIR}/{newest}"}, owed
    assert f"{_STAMP_3942[:10]}.3942-" not in owed[0], owed[0]


def test_the_re_aim_is_untaken_rather_than_cost_the_fallback_its_own_sentence(tmp_path,
                                                                             isolated):
    """#3942's budget exception: where naming the committed extract cannot be afforded,
    the fresh name stands and #2382's fallback is what stays whole.

    The re-aim costs characters exactly where the source's free-name slot is OPEN: there
    `_witness_artifact` answers with the bare basename, and a dated sibling is 26 characters
    dearer, inside a note whose command already eats the 233-character budget
    `_rederive_command`'s docstring states against this very store name. This shape measured
    611 of 600 with the pointer already dropped by #3175's own ladder — which is why the
    trade is made against a value re-derived from the emitted note (the same note with the
    sibling substituted into the command) and not against a quoted number. The sentence a
    truncation would take is "…say so rather than ordering the store", the one instruction
    that stops a round committing a 30 MB store into a vault already holding 108 MB, so it
    keeps its destination: this demand goes back to ordering a slot to write into, and the
    pointer's "measure those first" is left pointing at the bytes that exist. It is a real
    loss, which is why it is pinned here rather than mentioned in passing: on this one shape
    the demanded path still does not exist on disk.
    """
    long_store = ("~/lloyd-data/_pipeline/reflection/"
                  "a-quite-long-live-store-name-that-keeps-going.sqlite")
    tail = B._witness_family_tail(B._witness_target(long_store))
    _vault_witness(tmp_path, f"2026-10-01.111{tail}", body="x")
    _vault_witness(tmp_path, f"2026-10-02.222{tail}", body="x")
    sib = B._committed_witness_sibling_names(long_store)[-1]
    art = B._witness_artifact(long_store, item_id=3942)
    assert sib.endswith(tail) and len(sib) > len(art), (
        f"fixture: {sib} is not the dearer spelling of {art}")

    note = B._over_bound_extract_demand(long_store, item_id=3942)
    assert "committed to" not in note, f"the affordable form is the roomy one: {note}"
    unaffordable = note.replace(f"a='{art}'", f"a='backlog/data/{sib}'")
    assert len(unaffordable) > B.CLAUSE_MAX_CHARS, (
        f"the re-aim was affordable at {len(unaffordable)} chars, so this rung should not "
        f"have fired: {note}")
    assert len(note) <= B.CLAUSE_MAX_CHARS, f"{len(note)} chars over the cap: {note}"
    assert B.clean_clauses([note]) == [note], "the emitted note was the truncated one"
    assert note.endswith("say so rather than ordering the store."), note
    assert set(_demanded_paths(note)) == {art}, (
        f"the affordable note did not fall back to the fresh name {art}: {note}")



# ── a digest-quoted witness is only copyable while the digest holds (#4342) ──────
#
# `~/.local/share/ai-engineer/seen.json` has collected this demand on five items — #2336
# twice (`owed_settled` 2026-10-08T19:46:04 and 2026-10-22T05:29:42, both ruling that a
# copy pins nothing), #4201, #4339 and #4340 — and reproduces none of them. The monitor
# rewrites it (`scripts/youtube_channel_monitor.py`'s `save_state()`), while an item quotes
# one morning's digest: #4201 cites
# `6a4865ae44251deb402dd0d6484d6eefd7e14bd6cc1a25f282932d803a0b9ef1` and `sha256sum` of the
# store on 2026-11-19 answered
# `2153c21acb63852ea1b4a116c01a1704fea0806853f02c634359767d7415c588`. A copy taken now
# matches neither, so the demand was an order to produce a witness that contradicts the
# item it pins — and the item it produced, #4340, asked to commit 866 KB of a mode-600 state
# file and was closed `stale` 27 minutes after creation.
#
# What the skip must not become is a blanket skip. The board scan in the triage found 71
# published demands with a 64-hex inside ±1.5 KB of them, 40 quoting a digest that STILL
# equals the file — a closed round's `gate.json`, immovable now — and those demands are
# right, so they must keep firing. Each node below pins one side of that line; the last two
# pin the boundaries the triage named: pairing per citation rather than per item, and no
# read of a store the size bound has already refused.
HASH_QUOTED_THEN_MOVED = "6a4865ae44251deb402dd0d6484d6eefd7e14bd6cc1a25f282932d803a0b9ef1"


def _digest_of(path: Path) -> str:
    """What `sha256sum` answers for these bytes — the figure an item would quote."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _live_state(tmp_path: Path, name: str = "seen.json") -> Path:
    """A mutable state file where no git tree reaches it, as `seen.json` is."""
    d = tmp_path / "share" / "ai-engineer"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text('{"urls": ["https://a", "https://b"]}\n')
    return p


def _owed(text: str, item_id: int = 4342) -> "list[str]":
    """The text through the owed route, returning the OWED half of the pair.

    Every demand this item is about was published there. Each node asks the graded half the
    same question too, because a skip that spares only one destination is not a skip. The
    owed route answers `(clauses, owed)` and the graded route one list (#2289), so both
    helpers read the shape rather than assume it.
    """
    out = B.add_witness_artifact_clause([], text, route_to_owed=True, item_id=item_id)
    return out[1] if isinstance(out, tuple) else []


def _demands(out: "list[str]") -> "list[str]":
    """The copy demands in an owed list, with the skip notes filtered out.

    A stale digest now speaks — one owed note naming the witness it declined (#4342) — so a
    node that counts demands must not count that sentence as one. Clause 1 and clause 5 pin
    the note's presence from the other side.
    """
    return [o for o in out if "witness bytes have no history" in o]


def _graded(text: str, item_id: int = 4342) -> "list[str]":
    out = B.add_witness_artifact_clause([], text, item_id=item_id)
    return out[0] if isinstance(out, tuple) else out


def test_a_stale_quoted_digest_publishes_no_copy_demand_on_either_destination(tmp_path):
    """#4342 clause 1: once the quoted instant is gone, no copy is demanded for it.

    The text is #4339's shape: a live state file, the figures it held at the reading
    (18,687 lines / 866,062 bytes as at 2026-11-19 — which is what makes a copy demand look
    executable to a reader), and a digest that no longer describes the bytes. Neither
    destination carries a copy demand. The control is the same text with the file's real
    digest substituted, so exactly one figure in the text differs and nothing else can
    explain the silence.
    """
    store = _live_state(tmp_path)
    text = (f"Adoptable? The monitor's state at `{store}` is 3 lines of seen URLs, "
            f"866,062 bytes at the reading, sha256 {HASH_QUOTED_THEN_MOVED}.")
    assert _graded(text) == [], "a stale digest still bought a graded copy demand"
    owed = _owed(text)
    assert not [d for d in owed if "witness bytes have no history" in d], \
        f"the owed route kept the copy demand the graded route dropped: {owed}"
    assert len(owed) == 1 and "No copy demand for" in owed[0] and str(store) in owed[0], \
        f"the skip must report itself to owed rather than go silent: {owed}"
    assert len(_demands(_owed(text.replace(HASH_QUOTED_THEN_MOVED,
                                           _digest_of(store))))) == 1, \
        "the digest is the only difference, so a live one must buy the demand back"


def test_a_matching_digest_keeps_the_demand_and_asks_for_sha256sum(tmp_path):
    """#4342 clause 2: a digest that still holds is worth archiving, and reproducibly.

    `wc -l -c` cannot answer a hash claim — its own docstring says the byte count is what
    makes the figure unfakeable — so a demand that pinned a quoted digest with a line count
    would assert an unfakeable figure it never checks. The command named in the demand has to
    be the one whose output IS the quoted figure, and an extract cannot carry a digest of the
    whole, so the demand asks for the bytes whole.
    """
    store = _live_state(tmp_path, "state.json")  # in neither registry: seen.json is dated (#4492)
    live = _digest_of(store)
    text = f"The state at `{store}` is 3 lines, 41 bytes, sha256 {live} at the read."
    out = _owed(text)
    assert len(out) == 1, f"a digest that matches must still be asked for: {out}"
    d, = out
    assert "`sha256sum backlog/data/state.json`" in d, d
    assert "wc -l -c" not in d, f"a line count cannot reproduce a digest: {d}"
    assert "an extract reproducing the same numbers" not in d, \
        f"an extract has no digest of the file: {d}"
    assert "whole" in d, f"a digest needs the bytes whole, and the demand says so: {d}"
    assert "git" not in d, f"the demand orders vault bytes, not a repo commit: {d}"
    assert len(_graded(text)) == 1, "the graded route must keep the demand too"


def test_a_citation_with_no_digest_is_untouched_and_worded_exactly_as_today(tmp_path):
    """#4342 clause 3: a figure-only citation gets its demand, byte for byte as now.

    Compared against `_demand_sentence`, the spelling this file already keeps for exactly
    that purpose, rather than against fragments: the older skips "may not become a blanket
    skip", and re-wording the demand while adding a third skip would be that in a costume.
    """
    store = _live_state(tmp_path, "state.json")
    art = "backlog/data/state.json"
    text = f"`{store}` is 1 line of state, 41 bytes"
    out = _owed(text)
    assert out == [_demand_sentence(art).replace("`X`", f"`{store}`", 1)], out
    assert "sha256sum" not in out[0], \
        f"a text with no digest must not be handed a digest demand: {out[0]}"


def test_a_digest_stated_for_one_file_does_not_silence_the_demand_for_another(tmp_path):
    """#4342 clause 4: pairing is per citation, never per item — #4256's shape.

    #4256 quotes `6335d1e09c566430aa1a2a1f662c9a56382cb73c64f9e867a4f4ab5d8960126d` as the
    baseline digest of `tests/fixtures/vllm_prefix_miss_2026-11-18.json` while the copy
    demand on the same item names a service log. A digest matched to a demand by nearness
    across the whole item would silence that demand permanently on a hash of some other file,
    so the pairing happens inside one citation and the log keeps its `wc -l -c`.
    """
    logs = tmp_path / "lloyd-data" / "logs" / "services"
    logs.mkdir(parents=True)
    svc = logs / "agent-llm-primary.log"
    svc.write_bytes(b"x" * 40)
    fx = tmp_path / "lg" / "tests" / "fixtures"
    fx.mkdir(parents=True)
    baseline = fx / "vllm_prefix_miss_2026-11-18.json"
    baseline.write_text("{}\n")
    text = (f"Baseline sha256 of `{baseline}` = {HASH_QUOTED_THEN_MOVED} for "
            "comparison, 2 bytes.\n"
            f"The live copy that shows the recurrence is `{svc}`, 40 bytes.")
    out = _owed(text)
    assert len(_demands(out)) == 1, f"a hash of one file silenced a demand: {out}"
    d, = _demands(out)
    assert f"`{svc}`" in d, d
    assert "wc -l -c" in d, \
        "this citation quotes no digest for THIS file, so its command is unchanged: " + d
    notes = [o for o in out if "No copy demand for" in o]
    assert len(notes) == 1 and str(baseline) in notes[0], \
        f"the declined witness is named in a note, never demanded: {out}"
    joined = (f"sha256 {HASH_QUOTED_THEN_MOVED} of `{baseline}`, 2 bytes, and "
              f"`{svc}` 40 bytes in the same sentence")
    out = _owed(joined)
    assert len(_demands(out)) == 1 and f"`{svc}`" in _demands(out)[0], \
        "the nearest path in the citation owns the digest, so the farther one is free: " \
        + str(out)


def test_one_stale_digest_witness_does_not_skip_the_live_one_beside_it(tmp_path):
    """#4342 clause 5: the skip is per token — one stale digest, one live, one demand.

    Two witnesses in two citations of one item, which is what a triaged body looks like when
    it cites a state file and an artifact. An item-wide answer takes the wrong half of the
    pair whichever way it goes, so the surviving demand is asserted to be the
    digest-matching one and the stale path is asserted absent from the sentence.
    """
    moved = _live_state(tmp_path, "state-a.json")
    holds = _live_state(tmp_path, "state-b.json")
    # Different bytes: `_live_state` writes the same body twice, and two stores with identical
    # content make "which one is the stale witness?" unanswerable — a digest quoted for either
    # reproduces both, so the demand that comes back for `state-a.json` would be correct. The
    # clause is about two files that differ, so the fixture has to.
    moved.write_text('{"urls": ["https://gone"]}\n', encoding="utf-8")
    assert _digest_of(moved) != _digest_of(holds)
    text = (f"`{moved}` is 1 line of state, 30 bytes, sha256 {HASH_QUOTED_THEN_MOVED}.\n"
            f"`{holds}` is 1 line of state, 41 bytes, sha256 {_digest_of(holds)}.")
    out = _owed(text)
    assert len(_demands(out)) == 1, f"expected exactly one demand, got {out}"
    d, = _demands(out)
    assert f"`{holds}`" in d, d
    assert f"`{moved}`" not in d, f"the stale witness was demanded anyway: {d}"
    assert "sha256sum" in d, f"the survivor is the digest-quoted witness: {d}"


def test_an_over_bound_store_is_never_hashed_and_keeps_its_extract_demand(tmp_path):
    """Guard: the caveat's other half — the digest read never touches an over-bound store.

    Reading a store above `WITNESS_MAX_BYTES` just to fail a digest comparison is the cost
    the size bound exists to refuse, so `_witness_sha256` answers None there and the token
    never reaches the comparison. What must survive is #2382's extract note, a different
    demand on different bytes: the graded list stays empty for it, as it was before this item
    existed, and the owed list still carries the extract demand itself.
    """
    d = tmp_path / "share"
    d.mkdir()
    store = d / "big.jsonl"
    store.write_bytes(b"y" * (B.WITNESS_MAX_BYTES + 8))
    assert B._witness_sha256(store) is None, \
        "an over-bound store was read whole to fail a digest comparison"
    text = (f"The ledger at `{store}` is {B.WITNESS_MAX_BYTES + 8} bytes whose sha256 "
            f"{HASH_QUOTED_THEN_MOVED} is why nothing reproduces it.")
    assert _graded(text) == [], "an over-bound store never earns a graded copy demand"
    out = _owed(text)
    assert len(out) == 1 and "WITNESS_MAX_BYTES" in out[0], \
        f"the digest skip swallowed the extract note: {out}"
    assert "sha256sum" not in out[0], out[0]


def test_the_sibling_demand_for_a_hash_quoted_witness_names_sha256sum(tmp_path):
    """Guard: the re-aimed sibling wording (#3872) follows the same command rule.

    A witness the vault already holds an extract of is re-aimed at that extract, and the same
    reasoning applies there: if the item quoted a digest, re-deriving a line count from the
    extract reproduces nothing. Both wordings are pinned on the builder so the untouched
    branch is shown unchanged rather than asserted similar.
    """
    art = "backlog/data/2026-11-01.2267-seen.json"
    plain = B._sibling_copy_demand(art, "json", "backlog/data")
    assert "re-derive the quoted report from" in plain, plain
    assert f"wc -l -c < {art}" in plain, plain
    hashed = B._sibling_copy_demand(art, "json", "backlog/data", hash_quoted=True)
    assert "re-derive the quoted digest from" in hashed, hashed
    assert f"sha256sum {art}" in hashed, hashed
    assert "wc -l -c" not in hashed, hashed
    for both in (plain, hashed):
        assert "`backlog/data` already commits a copy" in both, both
        assert "your own extract only if" in both, both


def _witness_target_reads(token: str) -> Path:
    """Where a `~`- or `$HOME`-spelled token actually points on this run."""
    return B._witness_target(token)


def test_the_item_s_real_store_at_a_stale_digest_asks_for_no_copy(tmp_path, monkeypatch):
    """The #4342 premise end to end at the path shape the item cites — HOME-spelled.

    `~/.local/share/ai-engineer/seen.json` is how every one of the five demands on this store
    names it, and `~` is a spelling none of the `tmp_path` nodes above exercise: the token
    `WITNESS_PATH_RX` returns is the tilde form, so the comparison that decides the skip runs
    on `expanduser` output, and a skip that only worked on absolute paths would leave the real
    items firing. `HOME` is pointed at a temporary directory holding a real store rather than
    read from the machine and skipped when absent: on a tree without the store the node would
    otherwise vanish, and a premise node that silently does not run is a premise that is not
    pinned. The digest is fabricated (`#4342 fabricated digest` hashed), so it can never
    equal any instant of any file.
    """
    home = tmp_path / "home"
    (home / ".local" / "share" / "ai-engineer").mkdir(parents=True)
    real = home / ".local" / "share" / "ai-engineer" / "seen.json"
    real.write_text('{"urls": ["https://a"]}\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    stale = hashlib.sha256(b"#4342 fabricated digest").hexdigest()
    cited = "~/.local/share/ai-engineer/seen.json"
    assert _witness_target_reads(cited) == real, "the fixture is not where the token resolves"
    assert stale != _digest_of(real), "the fabricated digest matched the store"
    text = (f"Adoptable idea? The monitor's state at `{cited}` is 18,687 lines / "
            f"866,062 bytes, sha256 {stale} at the reading.")
    assert _graded(text) == [], "the live store still takes a graded copy demand"
    out = _owed(text)
    assert len(out) == 1, f"expected one owed note, got {out}"
    assert "No copy demand for" in out[0], \
        "the skip went silent — owed must say why nothing was asked for: " + out[0]
    assert cited in out[0] and "wc -l -c" not in out[0], out[0]


def test_a_digest_stated_for_a_repo_relative_path_leaves_the_demanded_store_alone(tmp_path):
    """#4342 clause 4, as the board actually writes it: the owner is spelled relative.

    #4256's citation is `tests/fixtures/vllm_prefix_miss_2026-11-18.json` — no home, no
    leading slash — and #3484, #3541, #3585 and #3234 state their digests the same way
    (`backlog/data/denials.jsonl`, `…/kg.sqlite`, `backlog/data/flash-next-canary.jsonl`).
    `WITNESS_PATH_RX` refuses a relative tail ON PURPOSE (#1886), so an owner-matcher built on
    it sees no owner at all and hands the digest to the next path in the sentence: the store
    the text never hashed loses its demand and gains a "No copy demand for" note blaming it
    for another file's bytes. Ownership therefore goes through `_PINNED_PATH_RX` and
    `_pinned_candidates`, the same resolution the #2267 basename skip uses. Both spellings of
    the same false pairing are asserted, because the absolute one already worked and pinning
    only it is what let this through the last review.
    """
    logs = tmp_path / "lloyd-data" / "logs" / "services"
    logs.mkdir(parents=True)
    svc = logs / "agent-llm-primary.log"
    svc.write_bytes(b"x" * 40)
    fixture_rel = "tests/fixtures/vllm_prefix_miss_2026-11-18.json"
    # One sentence: the digest, its relative owner, and the demanded store. No `. ` or
    # newline before the end, so no citation split can be what saves the demand here.
    same_sentence = (f"Baseline sha256 of {fixture_rel} = {HASH_QUOTED_THEN_MOVED} for the "
                     f"recurrence, and the live copy that shows it is `{svc}` at 40 bytes.")
    out = _owed(same_sentence)
    demands = _demands(out)
    assert len(demands) == 1, \
        f"a repo-relative owner went unseen and its digest silenced this store: {out}"
    assert f"`{svc}`" in demands[0] and "wc -l -c" in demands[0], demands[0]
    assert [o for o in out if "No copy demand for" in o] == [], \
        f"the store was blamed for a digest about another file: {out}"
    # The order where the relative owner is load-bearing rather than belt-and-braces: the
    # digest leads, so the only other path on its side is the demanded store itself. An owner
    # matcher built on `WITNESS_PATH_RX` sees no relative path at all and picks `{svc}` —
    # suppression from a hash of a file the demand never named.
    digest_leads = (f"sha256 {HASH_QUOTED_THEN_MOVED} of {fixture_rel}, 2 bytes, "
                    f"and `{svc}` 40 bytes, both from the same run.")
    out_leads = _owed(digest_leads)
    assert len(_demands(out_leads)) == 1 and f"`{svc}`" in _demands(out_leads)[0], \
        f"a relative owner named after the number was not seen as an owner: {out_leads}"
    absolute = same_sentence.replace(
        fixture_rel, f"{Path(__file__).resolve().parents[0] / 'fixtures' / 'vllm_prefix_miss_2026-11-18.json'}")
    out_abs = _owed(absolute)
    assert len(_demands(out_abs)) == 1 and f"`{svc}`" in _demands(out_abs)[0], \
        f"the same pairing written absolutely changed the answer: {out_abs}"
    # And the well-formed version of the same pairing: the digest in one citation, the store
    # in the next. #4256's real body reads this way, which is why `_WITNESS_CITATION_SPLIT_RX`
    # cuts on a sentence end as well as a blank line.
    separate = (f"Baseline sha256 of {fixture_rel} = {HASH_QUOTED_THEN_MOVED} for the "
                f"recurrence.\nThe live copy that shows it is `{svc}` at 40 bytes.")
    out_sep = _owed(separate)
    assert len(_demands(out_sep)) == 1 and f"`{svc}`" in _demands(out_sep)[0], out_sep
    assert [o for o in out_sep if "No copy demand for" in o] == [], out_sep


def test_a_citation_naming_a_path_on_both_sides_of_a_digest_attributes_it_to_nobody(tmp_path):
    """The order that made SM_20261121_133517 fail review, pinned as a falsifying test.

    The review put the demanded store FIRST and the digest's true owner SECOND —

        the live copy is `{svc}` at 40 bytes; baseline sha256 … of tests/fixtures/….json

    — and measured that the demand vanished, replaced by a "No copy demand for `{svc}`" note:
    nearest-path-ending-before owned the number because nothing asked whether a path also
    FOLLOWED it. Same false pairing as the node above, arriving from the other direction, and
    it is the direction this item's clause 4 names. Both orders are pinned because one node
    per direction is what finding it took — the relative-owner node above puts its store
    second and passed on the buggy code.
    """
    logs = tmp_path / "lloyd-data" / "logs" / "services"
    logs.mkdir(parents=True)
    svc = logs / "agent-llm-primary.log"
    svc.write_bytes(b"x" * 40)
    both_sides = (f"The live copy is `{svc}` at 40 bytes; baseline sha256 "
                  f"{HASH_QUOTED_THEN_MOVED} of tests/fixtures/vllm_prefix_miss_2026-11-18.json")
    out = _owed(both_sides)
    demands = _demands(out)
    assert len(demands) == 1, \
        f"the demanded store was named before the number and lost its demand to a fixture: {out}"
    assert f"`{svc}`" in demands[0] and "wc -l -c" in demands[0] and "sha256sum" not in demands[0], \
        f"an unattributed digest changed the demand's wording: {demands[0]}"
    assert [o for o in out if "No copy demand for" in o] == [], \
        f"the store was blamed for a digest about another file: {out}"
    # The abstention is about the digest only: on the graded route, where the demand lands in
    # the clause list instead of owed, the store still gets its clause — an unattributed
    # number must not change either destination.
    graded = _graded(both_sides)
    assert len(graded) == 1 and "witness bytes have no history" in graded[0] \
        and f"`{svc}`" in graded[0], graded


def test_the_nearest_path_on_the_digest_s_side_is_its_owner(tmp_path):
    """The abstention is for a citation with two CANDIDATE SIDES, not for two paths.

    "`{a}` is 2 bytes and `{b}` is 5 bytes, sha256 X" puts both paths on the same side of the
    number, which is ordinary prose and exactly the shape of the 40 board citations whose
    digest still matches and whose demand must keep firing. Absteining there would lose the
    demand a second time. The closest path on the occupied side owns the number and every
    path further away does not — the same rule, checked in both directions.
    """
    fx = tmp_path / "lg" / "tests" / "fixtures"
    fx.mkdir(parents=True)
    a, b = fx / "a.json", fx / "b.json"
    a.write_bytes(b"hi")
    b.write_bytes(b"there")
    # One demand per item, taken by the first eligible token, so `a` is what comes back — and
    # what the node pins is that a digest belonging to `b` neither silences it nor renames its
    # command, and books no note against either file.
    text = f"`{a}` is 2 bytes and `{b}` is 5 bytes, sha256 {_digest_of(b)} at the reading."
    out = _owed(text)
    assert [o for o in out if "No copy demand for" in o] == [], \
        f"the digest belongs to the nearer path, not to `{a}`: {out}"
    demands = _demands(out)
    assert len(demands) == 1 and f"`{a}`" in demands[0], out
    assert "wc -l -c" in demands[0] and "sha256sum" not in demands[0], demands[0]
    # And the nearer path is the one that answers for the number: `_digest_of(a)` is quoted
    # after `{b}`, so `b` is attributed and skipped — while `a`'s own demand survives and
    # changes wording by itself, because a digest equal to its bytes needs no word order to
    # pair with it. That is the byte-proven branch of `_witness_digest_state`, and it is what
    # keeps a mis-seen owner from ever costing the true owner its witness.
    moved = (f"`{a}` is 2 bytes and `{b}` is 5 bytes, sha256 {_digest_of(a)} at the reading.")
    moved_out = _owed(moved)
    notes = [o for o in moved_out if "No copy demand for" in o]
    assert len(notes) == 1 and f"`{b}`" in notes[0] and f"`{a}`" not in notes[0], \
        f"the nearer path on the occupied side is the one that answers for the number: {notes}"
    moved_a = next(d for d in _demands(moved_out) if f"`{a}`" in d)
    assert "sha256sum" in moved_a and "wc -l -c" not in moved_a, moved_a


def test_the_stale_digest_note_is_gated_by_the_clause_cap(tmp_path):
    """The skip's owed note sits under `MAX_CLAUSES` like every other destination.

    `add_witness_artifact_clause` says the cap "gates BOTH destinations, and now literally
    so", and #2289 clause 4 / #2382 clause 5 are the rulings that put the owed note behind it.
    The note is decided inside the token loop, so it is the one destination that can quietly
    reach an item already at its cap — the quiet growth past the item's own prose that the
    budget exists to stop. Both sides are pinned: one clause below the cap the note is
    published, at the cap nothing is.
    """
    cited = _live_state(tmp_path)
    text = f"The state at `{cited}` is 1 line, 41 bytes, sha256 {HASH_QUOTED_THEN_MOVED}."
    _, owed = B.add_witness_artifact_clause(
        [f"- clause {i}" for i in range(B.MAX_CLAUSES - 1)], text,
        route_to_owed=True, item_id=4342)
    assert len(owed) == 1 and "No copy demand for" in owed[0], owed
    _, capped = B.add_witness_artifact_clause(
        [f"- clause {i}" for i in range(B.MAX_CLAUSES)], text,
        route_to_owed=True, item_id=4342)
    assert capped == [], \
        f"a contract at its cap of {B.MAX_CLAUSES} clauses received generated prose: {capped}"


def test_an_uppercase_digest_paste_keeps_today_s_demand(tmp_path):
    """The known limit of the lowercase-only digest pattern, pinned rather than assumed.

    `_WITNESS_DIGEST_RX` matches lowercase hex, so a pasted UPPERCASE digest is not read as a
    digest claim at all and the witness keeps the line/byte demand: clause 2's `sha256sum`
    wording is unmet for that one spelling, and the cost is a redundant ask rather than a
    silent skip. `sha256sum` and `shasum -a 256` print lowercase, and every digest citation
    #4342's triage measured on the board is lowercase, which is why the class stops there. If
    uppercase pastes show up, widening the pattern is the fix and this node is the record of
    what changes.
    """
    cited = _live_state(tmp_path)
    text = (f"The state at `{cited}` is 1 line, 41 bytes, "
            f"sha256 {HASH_QUOTED_THEN_MOVED.upper()} at the reading.")
    out = _owed(text)
    assert [o for o in out if "No copy demand for" in o] == [], \
        f"an uppercase digest was read as a digest claim: {out}"
    assert len(_demands(out)) == 1 and "wc -l -c" in _demands(out)[0], out


def test_the_re_aimed_sibling_demand_names_sha256sum_for_a_hash_quoted_witness(tmp_path):
    """#4342 clause 2 on the #3872 branch: the re-aim inherits the command, not just the sentence.

    `add_witness_artifact_clause` builds the demand in two places — the fresh-name copy
    demand and the re-aim at an extract the vault already commits — and each has to carry the
    digest answer across its own hand-off. The vault holds
    `2026-11-01.4342-ai-engineer-seen.json`, an extract of the cited store under the family
    tail `_witness_family_tail` defines, so the demand is the re-aim and not a fresh slot. With
    a digest that still matches it must say `sha256sum` of those committed bytes; with the same
    store quoted by line count only it must say `wc -l -c`, which is #4342 clause 3's
    untouched wording arriving at the other destination.
    """
    store = _live_state(tmp_path)
    art = "backlog/data/2026-11-01.4342-ai-engineer-seen.json"
    _vault_witness(tmp_path, "2026-11-01.4342-ai-engineer-seen.json",
                   body=store.read_text(encoding="utf-8"))
    hashed = _owed(f"`{store}` is 1 line, 41 bytes, sha256 {_digest_of(store)} at the read.")
    assert len(_demands(hashed)) == 1, hashed
    assert f"`sha256sum {art}`" in _demands(hashed)[0], _demands(hashed)[0]
    assert "wc -l -c" not in _demands(hashed)[0], _demands(hashed)[0]
    plain = _owed(f"`{store}` is 1 line, 41 bytes of seen URLs")
    assert len(_demands(plain)) == 1, plain
    assert f"wc -l -c < {art}" in _demands(plain)[0], _demands(plain)[0]
    assert "sha256sum" not in _demands(plain)[0], _demands(plain)[0]


# ══════════════════════════════════════════════════════════════════════════
# #4502: an over-bound store may already have a COMMITTED home elsewhere in  #
# the vault, and the demand never asked it.                                   #
# ══════════════════════════════════════════════════════════════════════════
#
# `_over_bound_extract_demand` looked for prior extracts among SIBLINGS OF THE
# DESTINATION — the dated files under `backlog/data/` — and never asked whether the store
# it is citing is itself committed somewhere else in the vault. The verdicts ledger is the
# exhibited case, measured at triage on 2026-11-22: the live store read 854 lines /
# 1,602,119 B, over `WITNESS_MAX_BYTES = 1,048_576`, while `scripts/skill_verdicts.py:161`
# `DEFAULT_MIRROR` keeps a durable copy at `memory/skill-verdicts/verdicts.jsonl` that was
# tracked, clean at HEAD, 854 / 1,602,119 as well, and 0 live-only / 0 mirror-only lines.
# The demand fired anyway — 475 characters ending at `wc -l -c <
# backlog/data/2026-10-26.3362-reviews-verdicts.jsonl` and "publish a new file only if
# none reproduces the figure" — so the round it books would commit a second copy of bytes
# git already holds, and #4500 has carried that demand on an open item ever since.
#
# Two rails this section pins that a naive fix would miss, both named in triage:
#   * the candidate comes from the store's DECLARED mirror path, never from a basename
#     probe — the live vault answers `git ls-files | grep 'verdicts.jsonl$'` with FIVE
#     paths, four of them under `backlog/data/`, which is the directory the sibling ladder
#     already covers; and
#   * the equality is the measured FIGURE, not md5 — live and mirror differ in line ORDER
#     only, so `lb == mb` is False on the real fixture and a byte-identity clause would
#     refuse the one case the item was filed for.

#: The vault slot `scripts/skill_verdicts.py` declares for the verdicts ledger
#: (`DEFAULT_MIRROR`, :161), spelled as the item spells it: a rename in the declaring
#: module moves this constant and every node that reads it, rather than switching the
#: probe off silently.
_MIRROR_REL = "memory/skill-verdicts/verdicts.jsonl"
#: … and the slot `scripts/iv_metrics_mirror.py:83` declares for the IV metrics series,
#: which is the second half of the registry and the reason it is a registry.
_IV_MIRROR_REL = "knowledge/inner-voice/iv-metrics.jsonl"

#: 100,000 rows of one 11-byte line: 1,100,000 bytes, over the 1,048,576 ceiling by
#: 51,424, and small enough that committing the mirror in a temp repo costs milliseconds.
#: The figure is derived from the body rather than typed, so the fixture and the assertion
#: cannot drift apart.
_MIRROR_BODY = '{"row": 1}\n' * 100_000
_MIRROR_FIGURE = f"{_MIRROR_BODY.count(chr(10))} {len(_MIRROR_BODY)}"


def _mirror_fixture(tmp_path, monkeypatch, *, module: str = "scripts.skill_verdicts",
                    store_attr: str = "DEFAULT_STORE",
                    mirror_attr: str = "DEFAULT_MIRROR",
                    store_name: str = "verdicts.jsonl",
                    mirror_rel: str = _MIRROR_REL,
                    mirror_body: str = _MIRROR_BODY, commit_mirror: bool = True,
                    dirty: bytes = b"", siblings: tuple[str, ...] = (),
                    store_body: str = None):
    """An over-ceiling store, the mirror its own module declares, and a git vault holding it.

    `store_body` exists because #4840's question is about the RELATION between the store's
    rows and the blob's, and the shipped fixture is 100,000 copies of one line — a store
    whose rows are indistinguishable can be lagged, reordered or diverged from only in the
    vacuous sense. It defaults to `_MIRROR_BODY`, so every node above this one lays the same
    bytes it always did.

    Three real things, not three assertions about them: the store is laid where the ledger
    lives (`_pipeline/skills/reviews/`), the vault at `tmp_path/vault` is a git tree with
    one seed commit so "HEAD moved" stays distinguishable from "HEAD exists", and the
    mirror is committed by `_git_commit` so `git ls-files --error-unmatch` answers about
    history rather than about a string. The two module attributes are what the builder is
    asked to read, so rebinding them here is the same seam `_vault_witness_dir` reads
    `app.paths.VAULT_ROOT` through: a node that hardcoded a path would pass with the
    registry deleted.

    `mirror_body` differing from the store's bytes is how a mirror that has LAGGED is
    reproduced; `dirty` adds bytes to the working copy only, which is how a mirror that is
    uncommitted at HEAD is reproduced; `siblings` are committed extracts of the same store
    under `backlog/data/`, i.e. the answer a basename probe would have given.
    """
    import importlib
    vault = _anchor_vault(tmp_path, monkeypatch)
    d = tmp_path / "lloyd-data" / "_pipeline" / "skills" / "reviews"
    d.mkdir(parents=True, exist_ok=True)
    store = d / store_name
    store.write_text(_MIRROR_BODY if store_body is None else store_body, encoding="utf-8")
    assert store.stat().st_size > B.WITNESS_MAX_BYTES, "the fixture is not over the bound"
    assert not B.in_git_tree(store), "only the temp vault may hold history here"
    mod = importlib.import_module(module)
    monkeypatch.setattr(mod, store_attr, store)
    mirror = vault / mirror_rel
    mirror.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, mirror_attr, mirror)
    if commit_mirror:
        mirror.write_text(mirror_body, encoding="utf-8")
        _git_commit(vault, mirror_rel)
    for name in siblings:
        _vault_witness(tmp_path, name, body="x")
        _git_commit(vault, f"backlog/data/{name}")
    if dirty:
        mirror.write_bytes(mirror.read_bytes() + dirty)
    return store, vault, mirror_rel


def _ladder_note(store, monkeypatch, item_id: int = 4502) -> str:
    """What the builder emits for `store` when the mirror probe finds nothing.

    That IS today's code path: #4502's branch is purely additive, so the note with the
    probe answering "no mirror" is byte-for-byte the note the builder emits on `main` —
    and the four #3942 nodes above (`…names_the_extract_the_vault_already_commits`,
    `…_newest_one_and_the_note_is_byte_stable`, `…_names_a_fresh_day`,
    `…_costs_the_note_no_characters`) pin that path's literal bytes, its sibling ladder
    and its closing fallback, and none of them is edited by this diff.
    """
    with monkeypatch.context() as mp:
        mp.setattr(B, "_committed_mirror_blob", lambda *a, **k: None)
        return B._over_bound_extract_demand(store, item_id=item_id)


def test_an_over_bound_store_with_a_tracked_declared_mirror_is_demanded_as_a_blob(
        tmp_path, isolated, monkeypatch):
    """#4502 clauses 1 and 3: the note names the committed blob, quotes the figure taken
    out of THAT BLOB, and orders no `backlog/data/` artifact at all.

    The command has to be runnable exactly as printed by a reader who has the vault and
    nothing else, which is why it is `git show HEAD:<vault-relative mirror> | wc -l -c`
    and not a path to a temp file: the mirror on disk can be ahead of, behind, or dirty
    against HEAD, and the bytes that carry the guarantee are the ones in history.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch)
    blob_figure = _wc_of(_anchor_blob(vault, "HEAD", rel))
    assert blob_figure == _MIRROR_FIGURE, blob_figure

    note = B._over_bound_extract_demand(store, item_id=4502)
    assert f"`git show HEAD:{rel} | wc -l -c`" in note, note
    assert f"-> `{blob_figure}`" in note, f"no blob figure in the note: {note}"
    assert "backlog/data" not in note, f"a backlog/data path survived: {note}"
    assert _demanded_paths(note) == [], note
    assert note.endswith("say so rather than ordering the store."), note
    assert note.count("rather than ordering the store") == 1, note
    assert len(note) <= B.CLAUSE_MAX_CHARS, f"{len(note)} of 600: {note}"
    assert B.clean_clauses([note]) == [note], f"truncated: {len(note)} chars"


def test_the_figure_a_mirror_demand_quotes_is_the_head_blob_s_not_the_working_copy(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 3's real content: with the working mirror DIRTY, the note still quotes
    HEAD's figure.

    `_blob_figure` exists because of #2954 — a round quoted the figure of whatever bytes
    were on disk when it looked, and history said something else — and this route inherits
    that machinery, so the same failure has to be impossible here. The fixture commits
    100,000 rows and then appends one more to the working copy only: the two figures
    genuinely differ, so a probe that measured the mirror file instead of the blob passes
    the equality test and prints the wrong number.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch, dirty=b'{"row": 1}\n')
    blob_figure = _wc_of(_anchor_blob(vault, "HEAD", rel))
    disk_figure = _wc_from_disk(vault / rel)
    assert blob_figure == _MIRROR_FIGURE, blob_figure
    assert disk_figure != blob_figure, (disk_figure, blob_figure)

    note = B._over_bound_extract_demand(store, item_id=4502)
    assert f"-> `{blob_figure}`" in note, note
    assert f"-> `{disk_figure}`" not in note, (
        f"the note quoted the working copy {disk_figure}, not HEAD: {note}")


def test_the_mirror_registry_follows_the_declaring_module_not_one_hardcoded_store(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 2: the candidate is resolved from the store's declared mirror path.

    Two modules declare a mirror on this box today — `scripts/skill_verdicts.py:161`
    (`memory/skill-verdicts/verdicts.jsonl`) and `scripts/iv_metrics_mirror.py:83`
    (`knowledge/inner-voice/iv-metrics.jsonl`) — and this node drives the SECOND one: a
    different store basename under a different declared vault path, so a builder that
    hardcoded the verdicts pair cannot pass. Rebinding the module attributes is also what
    makes the node fail on a registry read once at import: the lookup has to happen at call
    time, the way `_vault_witness_dir` reads `app.paths.VAULT_ROOT`.
    """
    store, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch, module="scripts.iv_metrics_mirror",
        store_attr="DEFAULT_SOURCE", mirror_attr="DEFAULT_MIRROR",
        store_name="iv-metrics.jsonl", mirror_rel=_IV_MIRROR_REL)
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert f"`git show HEAD:{rel} | wc -l -c`" in note, note
    assert f"-> `{_MIRROR_FIGURE}`" in note, note
    assert "backlog/data" not in note, note


def _git_repo_tracked(vault: Path, rel: str) -> bool:
    """Is `rel` under history in `vault`? `git ls-files --error-unmatch`, the probe the
    route itself uses, so the fixture asserts with the same instrument."""
    return subprocess.run(["git", "-C", str(vault), "ls-files", "--error-unmatch", "--",
                           rel], capture_output=True).returncode == 0


def test_a_declared_mirror_inside_the_witness_directory_is_refused_as_a_mirror(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 2, direction (a): a module that declared its mirror INSIDE the
    artifact directory is refused outright, and today's ladder stands.

    Those bytes are what the sibling ladder already covers — a `backlog/data/` extract is
    one item's cut of a store, not the store's own history — so calling one a mirror would
    have the demand quote an extract as if it were the ledger and retire the very ladder
    that points at it. The refusal is on the resolved vault-relative path, not on a
    basename, so a store that happens to be named like an extract still gets the probe.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch,
                                        mirror_rel="backlog/data/verdicts.jsonl")
    assert _git_repo_tracked(vault, rel), "the fixture did not track the extract"
    assert B._committed_mirror_blob(B._witness_target(store),
                                    B.WITNESS_ARTIFACT_DIR) is None, (
        "a backlog/data extract was accepted as a mirror")
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert "git show" not in note, f"an extract was demanded as a mirror blob: {note}"
    assert note == _ladder_note(store, monkeypatch), note


def test_a_committed_extract_matching_the_store_s_basename_never_wins_over_the_mirror(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 2, direction (b): the live box's shape. `git ls-files | grep
    'verdicts.jsonl$'` answers FIVE paths on `~/obsidian` — the mirror plus four
    `backlog/data/` extracts — so a probe that resolved "is this store committed?" by
    basename would land on an extract, which is what the ladder already covers and what
    #2444 keeps the free-name slot absent for.

    With the declared mirror tracked under `memory/skill-verdicts/` AND two committed
    extracts of the same store under `backlog/data/`, the note names the mirror's blob,
    no `backlog/data/` path, and no `Measure the … committed extracts` pointer.
    """
    store, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch,
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",
                  "2026-11-08.3940-reviews-verdicts.jsonl"))
    assert B._committed_witness_sibling_names(store) == [
        "2026-10-26.3362-reviews-verdicts.jsonl",
        "2026-11-08.3940-reviews-verdicts.jsonl"], "the trap's extracts are missing"
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert f"`git show HEAD:{rel} | wc -l -c`" in note, note
    assert "backlog/data" not in note, note
    assert "Measure the" not in note, note


def test_an_untracked_declared_mirror_emits_todays_note_byte_for_byte(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 4: declared is not committed. A mirror the module names but HEAD does
    not hold has no blob to demand, and the fallback ladder must arrive unchanged — the
    sibling ladder and "say so rather than ordering the store" verbatim.

    This is the state of a mirror between two nightly skills-mgmt syncs, which is most of
    the time: `git ls-files --error-unmatch` exits 1 and the builder owes no claim about
    bytes it cannot name.

    Two oracles, because one of them is not independent. `_ladder_note` re-enters this
    builder with the probe answering "no mirror", which proves the branch ADDS nothing but
    would keep passing if a later edit changed the ladder and the probe together; so the
    note is also compared against the ladder's own prose RECORDED HERE — both of the leads
    `demand()` may choose (roomy and compact, decided by the length of a `tmp_path` this
    assertion cannot control) carrying the same #3894 cap, the same destination, the same
    pointer and the same closing words.
    """
    store, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch, commit_mirror=False,
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
    assert not _git_repo_tracked(vault, rel), "the fixture committed the mirror"
    note = B._over_bound_extract_demand(store, item_id=4502)
    art = "backlog/data/2026-10-26.3362-reviews-verdicts.jsonl"
    roomy = (f"`{store}` is over the WITNESS_MAX_BYTES = 1,048,576 byte ceiling: do not "
             f"order it whole. What is owed is an extract of it — the subset that "
             f"reproduces the figure the item quotes, as at the reading — committed to "
             f"`{art}` and re-derived from it with `wc -l -c < {art}`. ")
    compact = (f"`{store}` over the WITNESS_MAX_BYTES = 1,048,576 byte ceiling: do not "
               f"order it whole. Owed: an extract reproducing the quoted figure as at the "
               f"reading, proved by `wc -l -c < {art}`. ")
    tail = ("Measure the 1 committed extract under `backlog/data/*-reviews-verdicts.jsonl` "
            "first; publish a new file only if none reproduces the figure, else say so "
            "rather than ordering the store.")
    assert note in (roomy + tail, compact + tail), f"{note!r}"
    assert note == _ladder_note(store, monkeypatch), note
    assert "git show" not in note, note
    assert note.endswith("rather than ordering the store."), note


def test_a_mirror_whose_blob_does_not_reproduce_the_store_emits_todays_note(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 4's other edge, re-pointed by #4840 at the shape it was always meant
    to hold: the mirror is tracked, but its HEAD blob carries a row the store does not, so
    it is not a lagging view of the store and the demand stays on the extract ladder.

    The body used to be 90,000 copies of the store's own row — a mirror that had merely
    fallen behind, which is precisely what #4840 decided to ACCEPT, because the vault
    commits this mirror nightly while the ledger appends all day and the refusal made the
    route fire only in the minutes after a sync. What exact figure equality bought, and
    what this node still pins, is the mirror holding something the store has lost: the
    `LEDGER_LOST` / `DISAGREEING` shape #1717 and #772 exist for. So the fixture lost one
    row of its own and gained one the store never had, and the assertion is unchanged:
    byte-identical to the ladder note, no `git show`. The lag that this node used to refuse
    is the first thing `test_a_lagging_mirror_blob…` pins as accepted.
    """
    store, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch,
        mirror_body='{"row": 1}\n' * 89_999
                    + '{"pattern_key": "Bash/grep", "verdict": "DISAGREEING"}\n',
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
    diverged = _wc_of(_anchor_blob(vault, "HEAD", rel))
    assert diverged != _MIRROR_FIGURE, diverged
    note = B._over_bound_extract_demand(store, item_id=4502)
    expected = _ladder_note(store, monkeypatch)
    assert note == expected, f"{note!r}\n!=\n{expected!r}"
    assert "git show" not in note, note
    assert "Measure the 1 committed extract under" in note, note
    assert note.endswith("else say so rather than ordering the store."), note


def test_a_store_that_declares_no_mirror_keeps_the_sibling_ladder_untouched(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 4 at the common case: a store with no declared mirror at all — the
    #3942 family fixture, whose basename `workers.db` no module claims — gets exactly the
    note that section pins: newest committed extract, its re-derive command, the closing
    fallback, and nothing about a blob.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, family = _family_store(tmp_path)
    note = B._over_bound_extract_demand(store, item_id=3942)
    assert note == _ladder_note(store, monkeypatch, item_id=3942), note
    assert set(_demanded_paths(note)) == {f"{B.WITNESS_ARTIFACT_DIR}/{family[-1]}"}, note
    assert note.endswith("say so rather than ordering the store."), note
    assert "git show" not in note, note


def test_naming_the_blob_is_paid_for_out_of_the_note_budget_and_never_off_the_fallback(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 5: the mirror branch is budget-gated the way #3942's destination swap
    is, at the longest store name this file uses and past it.

    First the name `a-quite-long-live-store-name-that-keeps-going.sqlite` that
    `_rederive_command`'s 233-character budget and `backlog.py`'s 611-of-600 note are both
    stated against (`.jsonl` here, because the mirror stores are JSONL): that spelling has
    to fit, or the route would never fire for a long-named store. Then a store name long
    enough that even the compact mirror wording cannot carry the blob — where the probe
    DOES find a reproducing mirror and the note still keeps the fresh/sibling destination,
    because `clean_clauses` truncates FROM THE END and the thing that disappears would be
    the sentence that stops a round ordering the store anyway.
    """
    monkeypatch.setattr(B, "now_stamp", lambda: _STAMP_3942)
    store, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch,
        store_name="a-quite-long-live-store-name-that-keeps-going.jsonl")
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert "git show" in note, f"the longest name lost the blob route: {note}"
    assert len(note) <= B.CLAUSE_MAX_CHARS, f"{len(note)} of 600: {note}"
    assert B.clean_clauses([note]) == [note], note
    assert note.endswith("say so rather than ordering the store."), note

    # A second store in the same vault, same bytes, absurdly long name: the mirror still
    # reproduces it, so the ONLY reason to refuse the blob is the budget.
    far = vault.parent / ("l" * 90) / "_pipeline" / "skills" / "reviews"
    far.mkdir(parents=True, exist_ok=True)
    unaffordable = far / ("q" + "u" * 150 + ".jsonl")
    unaffordable.write_text(_MIRROR_BODY, encoding="utf-8")
    monkeypatch.setattr("scripts.skill_verdicts.DEFAULT_STORE", unaffordable)
    assert B._committed_mirror_blob(B._witness_target(unaffordable),
                                    B.WITNESS_ARTIFACT_DIR) == (
        _MIRROR_REL, _MIRROR_FIGURE), "the probe stopped finding the reproducing blob"
    note2 = B._over_bound_extract_demand(unaffordable, item_id=4502)
    assert "git show" not in note2, (
        f"an unaffordable blob was named anyway: {len(note2)} chars")
    assert note2 == _ladder_note(unaffordable, monkeypatch), note2


def test_a_long_store_path_takes_the_mirror_demand_s_compact_wording_and_keeps_the_blob(
        tmp_path, isolated, monkeypatch):
    """#4502 clause 5's middle rung: a store path long enough to price the roomy wording
    out but short enough for the compact one still gets the BLOB, not the ladder.

    The first gate's review measured the band and found no fixture inside it — 179
    characters of store path cost 581, and at 355 both wordings fail — so the compact
    branch stood pinned by code only. The target here is computed from the emitted roomy
    note rather than typed (one measurement of that form's own cost, plus one character),
    and the store is laid at exactly that path length by padding a directory name, because
    `tmp_path` is not this test's to size. What the rung has to prove is a trade and not a
    preference: the blob survives the squeeze, only the phrasing goes.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch)
    wc = _wc_of(_anchor_blob(vault, "HEAD", rel))
    roomy = B._mirror_blob_demand(store, rel, wc)
    assert "needs no extract" in roomy, roomy
    assert len(roomy) <= B.CLAUSE_MAX_CHARS, f"{len(roomy)} of 600: {roomy}"
    one_p = tmp_path / "p" / "_pipeline" / "skills" / "reviews" / "verdicts.jsonl"
    target = B.CLAUSE_MAX_CHARS - (len(roomy) - len(str(store))) + 1
    pad = target - len(str(one_p)) + 1
    assert pad > 1, f"no room to price the roomy form out: {target} vs {len(str(one_p))}"
    long_store = (tmp_path / ("p" * pad) / "_pipeline" / "skills" / "reviews"
                  / "verdicts.jsonl")
    long_store.parent.mkdir(parents=True, exist_ok=True)
    long_store.write_text(_MIRROR_BODY, encoding="utf-8")
    assert len(str(long_store)) == target, (len(str(long_store)), target)
    monkeypatch.setattr("scripts.skill_verdicts.DEFAULT_STORE", long_store)

    note = B._over_bound_extract_demand(long_store, item_id=4502)
    assert "needs no extract" not in note, (
        f"the roomy form still fit at {target} store-path chars: {note}")
    assert f"`git show HEAD:{rel} | wc -l -c`" in note, (
        f"the blob was given up instead of compacted: {note}")
    assert f"-> `{wc}`" in note, note
    assert "backlog/data" not in note, note
    assert len(note) <= B.CLAUSE_MAX_CHARS, f"{len(note)} of 600: {note}"
    assert B.clean_clauses([note]) == [note], note
    assert note.endswith("say so rather than ordering the store."), note


def test_a_declared_mirror_in_a_vault_that_is_not_a_git_tree_owes_no_blob(
        tmp_path, isolated, monkeypatch):
    """#4502's floor, pinned rather than assumed: `git ls-files` answers about a
    repository, so in a vault that is only a directory the probe owes no blob and the note
    is the ladder's.

    The first gate's review named this seam because every missing-ground path collapses
    into one `None`, and `None` is correct behaviour only if it never costs the demand. The
    vault here is `isolated`'s — the directories the rest of this file writes witnesses
    into, with no `git init` anywhere above them — so the refusal is measured against the
    real `git` binary rather than a stubbed subprocess.
    """
    vault = tmp_path / "vault"
    d = tmp_path / "lloyd-data" / "_pipeline" / "skills" / "reviews"
    d.mkdir(parents=True, exist_ok=True)
    store = d / "verdicts.jsonl"
    store.write_text(_MIRROR_BODY, encoding="utf-8")
    mirror = vault / _MIRROR_REL
    mirror.parent.mkdir(parents=True, exist_ok=True)
    mirror.write_text(_MIRROR_BODY, encoding="utf-8")
    monkeypatch.setattr("scripts.skill_verdicts.DEFAULT_STORE", store)
    monkeypatch.setattr("scripts.skill_verdicts.DEFAULT_MIRROR", mirror)
    assert not (vault / ".git").exists(), "isolated's vault must not be a repo"
    assert store.stat().st_size > B.WITNESS_MAX_BYTES
    assert B._committed_mirror_blob(B._witness_target(store),
                                    B.WITNESS_ARTIFACT_DIR) is None
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert "git show" not in note, note
    assert note.endswith("rather than ordering the store."), note


def test_a_declaration_that_cannot_be_imported_is_skipped_and_its_neighbour_still_resolves(
        tmp_path, isolated, monkeypatch):
    """#4502: a registry entry whose module will not import must cost that entry alone.

    The loop `continue`s rather than returning for exactly this reason, and the failure is
    the ordinary one — a module attribute renamed, a module moved — so the shape is
    reproduced with a module that does not exist. Ahead of a good entry it must not poison
    the probe; alone, it must send the demand back to the ladder rather than raise, because
    this runs inside triage, on every item with an over-bound citation, and an exception
    here would take the owed-check pass down instead of one clause.
    """
    from scripts.automod import witness as W
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch)
    broken = ("scripts.no_such_store_module_at_all", "DEFAULT_STORE", "DEFAULT_MIRROR")
    monkeypatch.setattr(W, "_MIRROR_DECLARATIONS",
                        (broken, ("scripts.skill_verdicts", "DEFAULT_STORE",
                                  "DEFAULT_MIRROR")))
    assert B._committed_mirror_blob(B._witness_target(store),
                                    B.WITNESS_ARTIFACT_DIR) == (rel, _MIRROR_FIGURE), (
        "one unloadable entry cost the whole registry")
    monkeypatch.setattr(W, "_MIRROR_DECLARATIONS", (broken,))
    assert B._committed_mirror_blob(B._witness_target(store),
                                    B.WITNESS_ARTIFACT_DIR) is None
    note = B._over_bound_extract_demand(store, item_id=4502)
    assert "git show" not in note, note
    assert note.endswith("rather than ordering the store."), note


def test_the_owed_list_a_triage_publishes_carries_the_mirror_demand_not_a_copy_order(
        tmp_path, isolated, monkeypatch):
    """#4502's seam: the string that matters is the one `add_witness_artifact_clause`
    appends to `owed` for an item body that cites the store, because that is what reaches
    `record_verdict`, what the next round reads, and what #4500 carries today.

    The builder is one function; the boundary is the owed list. Nothing else may come back
    with it — no graded clause (the over-bound route never enters the contract, #2289), and
    no second demand for the same store.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch)
    clauses, owed = B.add_witness_artifact_clause(
        [], f"Re-running the ledger over `{store}` gave 23 lifts.",
        route_to_owed=True, item_id=4502)
    assert clauses == [], f"an over-bound store entered the graded contract: {clauses}"
    assert len(owed) == 1, owed
    assert f"`git show HEAD:{rel} | wc -l -c`" in owed[0], owed[0]
    assert "backlog/data" not in owed[0], owed[0]
    assert len(owed[0]) <= B.CLAUSE_MAX_CHARS, owed[0]

# ── seen.json is a declared rolling source (#4492) ────────────────────────────────
#
# `~/.local/share/ai-engineer/seen.json` is rewritten in place by the YouTube monitor's
# `save_state()` (`scripts/youtube_channel_monitor.py`, `STATE_FILE`), so a witness copied
# from it is a snapshot of a moving file: 866,062 B / 18,687 lines on 2026-11-19, 870,084 B /
# 18,773 lines on 2026-11-21. #4339 was publishing an undated `wc -l -c` demand on the
# bare slot for it — a re-derivation that goes false at the next write.
_SEEN_NAME = "seen.json"
_SEEN_SOURCE = "~/.local/share/ai-engineer/seen.json"
_SEEN_DATED = "backlog/data/2026-11-21.4342-ai-engineer-seen.json"


def _seen_witness():
    return B._witness_artifact(Path(_SEEN_SOURCE), taken=lambda d, n: False,
                               day="2026-11-21", item_id=4342)


def test_the_monitor_seen_store_is_a_declared_rolling_source(tmp_path, monkeypatch):
    """#4492. `seen.json` joins `_ROLLING_STATE_NAMES` by name, as #3644's member did.

    Clause 1: the member is declared, the predicate fires, and the retired-slot ban is the
    same two names. Clause 2: the item's own probe answers the dated slot. Clause 3: with the
    member seeded OUT the same probe gets the bare slot back, so the dated name is this
    member's doing and not a directory pattern's. Clause 4: a basename in neither registry,
    in the same directory, still takes the bare slot.
    """
    before = set(B._ROLLING_STATE_NAMES)
    assert _SEEN_NAME in B._ROLLING_STATE_NAMES, (
        "seen.json is not a declared rolling source, so a witness of the monitor's store "
        "still takes the undated bare slot #4339 was publishing")
    assert B._witness_name_must_be_dated(_SEEN_NAME) is True, (
        "the name is in the registry but the predicate that reads it did not fire")
    assert set(B._RETIRED_WITNESS_NAMES) == {"promotions.jsonl",
                                             "landed_outcomes.jsonl"}, (
        "the retired-slot ban moved while the rolling registry was widened")

    got = _seen_witness()
    assert got == _SEEN_DATED, (
        f"the emitter answered {got!r}; the tag is the source directory `ai-engineer`")
    bare = "backlog/data/" + _SEEN_NAME
    assert got != bare, "the bare slot is still on offer for a file save_state() rewrites"

    without = before - {_SEEN_NAME}
    assert without != before, "the member is not removable, so the seed tests nothing"
    monkeypatch.setattr(B, "_ROLLING_STATE_NAMES", frozenset(without))
    seeded = _seen_witness()
    assert seeded == bare, (
        f"with the member removed the emitter still answered {seeded!r}, so the dated "
        "name above is not this member's doing and the node proves nothing")
    assert B._witness_name_must_be_dated(_SEEN_NAME) is False, (
        "the predicate fired for a name in neither registry")
    monkeypatch.undo()

    assert set(B._ROLLING_STATE_NAMES) == before, "the seed leaked past the node"
    for undeclared in ("ai-engineer-notes.json", "index.db", "sessions.jsonl"):
        assert B._witness_name_must_be_dated(undeclared) is False, (
            f"{undeclared} dates too, so the registry widened by a rule, not a name")
        src = Path("~/.local/share/ai-engineer") / undeclared
        assert B._witness_artifact(src, taken=lambda d, n: False, day="2026-11-21",
                                   item_id=4342) == f"backlog/data/{undeclared}", (
            f"a name in neither set, in the SAME directory as seen.json, lost the bare "
            f"slot: {undeclared}")


# ---------------------------------------------------------------------------
# #4840 — the mirror is committed NIGHTLY and the store appends all day, so at nearly every
# instant a person or a job asks the question, HEAD's blob is BEHIND the store by whole
# appended rows. #4502 accepted only an exact figure match, so its route — the one that sends
# a reader to bytes git already holds instead of ordering a fresh extract — fired in the
# minutes after a sync and nowhere else. Measured at filing on the real ledger: store 1016
# lines / 2,038,640 bytes against blob 1015 / 2,032,813, mirror-only rows 0, live-only rows 1,
# and the blob is NOT a byte prefix (first differing line 170), because
# `skill_verdicts.sync_durable_copy` appends the latest row per key in sync-visit order rather
# than copying the ledger. So the relation that holds is containment of ROWS, which is
# order-free, and the relation that must keep failing is a blob holding a row the store has
# lost — the `LEDGER_LOST` / `DISAGREEING` shape #1717 and #772 exist for.
#
# Rows distinguishable from one another, because "which rows does the blob hold?" is
# unanswerable in a store of 100,000 identical lines. 30,000 rows is over the ceiling, so the
# builder under test is still the over-bound one.
_LAG_ROW = '{"pattern_key": "k%06d", "verdict": "pass"}\n'
_LAG_ROWS = [_LAG_ROW % i for i in range(30_000)]
_LAG_STORE = "".join(_LAG_ROWS)
#: Rows 1,000..29,999 then 0..997: 29,998 rows, every one of them still in the store, and the
#: file does not begin with the store's first row. A byte-prefix test refuses this.
_LAG_BEHIND = "".join(_LAG_ROWS[1000:] + _LAG_ROWS[:998])
#: The same 29,998 rows, same byte count, a different order — only the ORDER moved.
_LAG_PERMUTED = "".join(_LAG_ROWS[:998] + _LAG_ROWS[1000:])
#: `behind`'s length with its last row replaced by one the store never held, so the line count
#: still says "behind" and only the row content says "diverged".
_LAG_FOREIGN = ("".join(_LAG_ROWS[1000:29_998])
                + '{"pattern_key": "k000000", "verdict": "DISAGREEING"}\n')
#: The store's 30,000 rows plus a second copy of row 0: 30,001 lines, so the blob is AHEAD of
#: the store and the row-count guard refuses it before any blob bytes are read. Note what this
#: case is NOT: a mirror holding the store's exact multiset in a rotated order cannot reach the
#: count guard at all, because the same multiset means the same bytes and therefore the same
#: `wc -l -c`, which is #4502's fast path — so ahead-of-store and containment-clean are the
#: same refusal, and the count check is what catches the shape cheaply.
_LAG_AHEAD = _LAG_STORE + _LAG_ROW % 0
#: Every backticked `lines bytes` pair in a note — the instrument behind the claim that the
#: roomy and compact wordings print the same numbers, not just the same sentence.
_QUOTED_FIGURES = re.compile(r"`(\d+ \d+)`")

#: Production's store path, whose length the wording is budgeted against below.
_LAG_PROD_PATH = "/home/alansrobotlab/lloyd-data/_pipeline/skills/reviews/verdicts.jsonl"


def _lag_fixture(root: Path, monkeypatch, **kw):
    """`_mirror_fixture` at a root of its own, so one node can lay two or three pairs.

    Two things a sibling root needs and `_mirror_fixture` does not do for itself:
    `_anchor_vault` writes `backlog/data/.seed` into a directory the module's `isolated`
    fixture creates only at `tmp_path`, and the probe resolves its vault through
    `app.paths.VAULT_ROOT`, which `isolated` points at `tmp_path / "vault"`. Without the
    second, a probe aimed at a fixture under `tmp_path / "permuted"` would ask the FIRST
    vault about the mirror and answer "untracked", which is the wrong answer to the question
    the node is asking. Reusing `tmp_path` instead is worse: two pairs, one git tree, and the
    second commit is visible to the first.
    """
    (root / "vault" / "backlog" / "data").mkdir(parents=True, exist_ok=True)
    store, vault, rel = _mirror_fixture(root, monkeypatch, **kw)
    from app import paths
    monkeypatch.setattr(paths, "VAULT_ROOT", vault)
    return store, vault, rel


def test_a_mirror_behind_by_appended_rows_in_another_order_is_the_answer(
        tmp_path, isolated, monkeypatch):
    """#4840 clause 1: the lag is accepted, and the figure it reports is the BLOB's.

    The fixture is the production shape, not a convenient one: rows the store has, in an
    order the store does not use, short by two rows. `startswith` is False on it by
    construction and asserted false, so a future relaxation that reaches for a byte prefix
    reddens HERE instead of silently refusing the case this item exists for.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch, store_body=_LAG_STORE,
                                       mirror_body=_LAG_BEHIND)
    blob = _anchor_blob(vault, "HEAD", rel)
    live = _wc_from_disk(store)
    assert not store.read_bytes().startswith(blob), (
        "the fixture stopped being the shape a byte-prefix test refuses, so this node no "
        "longer distinguishes the relaxation #4840 chose from the one it rejected")
    probe = B._committed_mirror_blob(B._witness_target(store))
    assert probe is not None, (
        "a mirror holding no row the store lacks, behind only by appends, was refused: the "
        "#4502 route stays dead at every instant but the minute after a sync")
    assert tuple(probe) == (rel, _wc_of(blob)), (
        f"the answer must name the mirror and quote the BLOB's figure; store is {live}")
    assert probe[1] != live, (
        "the fixture's blob now measures the store, so this node has drifted onto the "
        "#4502 fast path and proves nothing about a lag")
    assert probe.live_wc == live, (
        f"the lag answer must carry the store's reading so the note can quote it; carried "
        f"{probe.live_wc!r} against {live}")


#: The store's own tail inside the data root, as `_mirror_fixture` lays it.
_PROD_TAIL = str(Path("lloyd-data") / "_pipeline" / "skills" / "reviews" / "verdicts.jsonl")

#: The one anchor short enough to host a store path of production's length: 4 characters.
_FIXED_LEN_ANCHOR = Path("/tmp")


def _pair_at_production_store_path_len(monkeypatch, *, store_body: str,
                                       mirror_body: str,
                                       siblings: tuple[str, ...] = ()):
    """A lag pair whose store sits at EXACTLY production's path length, and its throwaway root.

    The root's length is the whole problem: production's tail is `len(_PROD_TAIL)` = 50
    characters, so a 70-character store path leaves 20 for `anchor + '/' + name + '/'` — under
    the 4-character `/tmp` that is a 14-character name — and a root can only be shorter than
    its parent. It cannot live under `tempfile.gettempdir()`
    — the automod gate hands every child a `TMPDIR` of its own (`gate._child_tmpdir`, capped at
    `MAX_CHILD_TMPDIR = 48`, and 44 characters on this box:
    `~/lloyd-work/.t/<10 hex>`), and the refused round's node died exactly there, asking for -26
    characters of name. Nor can it live under pytest's `tmp_path`: that node measured 124.
    So this anchors at `/tmp`, whose length is the constant the arithmetic assumes (asserted,
    not assumed), and pays the inode cost the way the budget in pytest.ini allows — two small
    git trees, removed by the caller's `finally` and by the `raise` arm below, never retained.

    Every length is derived rather than typed: `want` is what is left once the anchor, its
    slash and the tail are paid for. A typed count is how the first cut landed 5 characters
    short and the second ignored the anchor's own length.
    """
    import shutil
    assert str(_FIXED_LEN_ANCHOR) == os.path.abspath(_FIXED_LEN_ANCHOR) == "/tmp", (
        f"the arithmetic below prices wording at production's store-path length assuming a "
        f"4-character anchor; this box's is {os.path.abspath(str(_FIXED_LEN_ANCHOR))!r}")
    # anchor + '/' + name + '/' + tail == production's length, so both slashes are paid for.
    want = len(_LAG_PROD_PATH) - len(str(_FIXED_LEN_ANCHOR)) - 2 - len(_PROD_TAIL)
    name = f"w4840{os.getpid()}".ljust(want, "0")
    assert len(name) == want, (
        f"{len(str(os.getpid()))} digits of pid plus the 5-character prefix do not fit the "
        f"{want} characters a 70-character store path leaves under a "
        f"{len(str(_FIXED_LEN_ANCHOR))}-character anchor")
    root = _FIXED_LEN_ANCHOR / name
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    try:
        store, vault, rel = _lag_fixture(root, monkeypatch, store_body=store_body,
                                        mirror_body=mirror_body, siblings=siblings)
        # Inside the try, so a fixture that lands at the wrong depth is removed too rather than
        # left under /tmp for the next author to find.
        assert len(str(store)) == len(_LAG_PROD_PATH), (
            f"the store landed at {len(str(store))} characters, not production's "
            f"{len(_LAG_PROD_PATH)}: {store}")
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return store, vault, rel, root


def test_the_lag_route_fires_at_production_s_store_path_length_and_orders_no_extract(
        tmp_path, isolated, monkeypatch):
    """#4840 clauses 1 and 4, graded: the whole route at production's path length.

    The clause this replaces asserted a live-state relation at an arbitrary instant, so the
    gate's own run of it measured a HOME with no vault under it. The claim worth pinning is not
    "today, on the live pair" — that is the `live_vault` node above, run by hand — it is that
    the route survives at the path the real ledger sits at. So the fixture here is laid at
    exactly `len(_LAG_PROD_PATH)` = 70 characters, over the same ceiling, with the same rows out
    of order, and beside it a committed sibling extract (the destination the ladder would have
    named), and the assertion runs the builder end to end rather than the wording helper alone:
    probe, then demand.

    Measured at this fixture: the note is 590 characters, inside `CLAUSE_MAX_CHARS = 600`, which
    is why the roomy lag wording is the one that ships at production's length; the same sentence
    at a 140- or 172-character store name is the compact form, priced in the budget node below.
    """
    import shutil
    store, vault, rel, root = _pair_at_production_store_path_len(
        monkeypatch, store_body=_LAG_STORE, mirror_body=_LAG_BEHIND,
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
    try:
        blob, live = _wc_of(_anchor_blob(vault, "HEAD", rel)), _wc_from_disk(store)
        assert blob != live, "the fixture's blob measures the store: this is the fast path"
        assert not store.read_bytes().startswith(
            _anchor_blob(vault, "HEAD", rel)), "the fixture stopped refusing a byte prefix"
        probe = B._committed_mirror_blob(B._witness_target(store))
        assert probe is not None, (
            "a lagging mirror at production's path length was refused, so the route this item "
            "exists for still does not fire where it has to fire")
        assert tuple(probe) == (rel, blob), (
            f"the answer must quote the blob's {blob}, not the store's {live}")
        note = B._over_bound_extract_demand(store, item_id=4840)
        assert f"`git show HEAD:{rel} | wc -l -c`" in note, note
        assert f"`{blob}`" in note and f"`{live}`" in note, (
            f"one of the two figures is missing at production's length: {note}")
        assert "backlog/data/" not in note, (
            f"the committed sibling extract was ordered anyway, at the length that matters: "
            f"{note}")
        assert _demanded_paths(note) == [], note
        assert note.endswith("say so rather than ordering the store."), note
        assert len(note) <= B.CLAUSE_MAX_CHARS, (
            f"{len(note)} of {B.CLAUSE_MAX_CHARS}: the fallback is what would truncate")
        assert B.clean_clauses([note]) == [note], f"truncated by the caller: {len(note)}"
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.live_vault
def test_the_live_ledger_asks_its_committed_mirror_and_stops_being_answered_with_nothing(
        monkeypatch):
    """#4840's acceptance check, re-run against the real store and the real vault.

    The instrument is the one the item was filed with: `_committed_mirror_blob` on the
    verdicts ledger, which answered `None` at filing while the store led HEAD's blob by one
    appended row. Both figures quoted in the failure messages are `wc -l -c` over bytes read
    from git and from disk, so the node measures rather than repeats the item's numbers.

    WHY THIS NODE CARRIES `live_vault` (the owed-check ruling on #4840, and the reason the
    last two gates refused the round rather than the change). It reads two paths under
    `Path.home()`, and the gate's `tests` rung runs the suite with HOME set to the round's own
    home — reported by that rung as its own `home` field, and for SM_20261204_113646 it was
    `/home/alansrobotlab/lloyd-work/SM_20261204_113646/home`, a tree holding nothing but the
    worktree. So under the gate `~/obsidian` and `~/lloyd-data` do not exist, and the node's
    green-in-a-fresh-process / red-in-the-gate shape was that displacement, not the arm.
    `pytest.ini` registers `live_vault` for exactly this ("reads the live `~/obsidian` vault,
    which no round under test controls") and the gate deselects it via `TESTS_MARK_EXPR`; the
    same file, the same reason, one node above this section's #1886 prose rail. The run that
    stands for this node is therefore the one the round ran by hand from the live checkout:

        cd ~/lloyd && .venvs/lloyd/bin/python -m pytest \\
            tests/test_witness_artifact_clause.py -k live_ledger -m live_vault -q

    WHAT IS GRADED is the RELATION, never a figure, because the live ledger grows: at filing
    the pair was 1016 / 2,038,640 against 1015 / 2,032,813, at the reopen it was
    1032 / 2,075,948 against 1031 / 2,070,121 — the same one-row lag, different numbers, which
    is why the item's original `probe[1] == '1015 2032813'` is dead and clause 1 now pins the
    relation instead. The relation is recomputed HERE, from the same bytes, and asserted
    against the probe's own answer, so the node fails if the arm and the definition ever come
    apart on 2 MB of real rows in a different ORDER — the case the 30,000-row fixture cannot
    reach. A rewrite landing between the two reads is retried, not believed.

    Three attributes are put BACK rather than left alone, because the harness points all three
    elsewhere for every node in this file: `app.paths.VAULT_ROOT`, which the autouse `isolated`
    fixture sends to a tmp vault, and `scripts.skill_verdicts.DEFAULT_STORE` /
    `DEFAULT_MIRROR`, which the harness anchors under a tmp data root at import. Those are what
    `_declared_mirror_rel` reads to decide which mirror a store has, so leaving one would have
    this node measure a fixture and report it as the live pair — the false green #4840 exists to
    close off. All three values are what production resolves them to, verified outside pytest by
    importing the module with `LLOYD_DATA=/home/alansrobotlab/lloyd-data`.
    """
    from collections import Counter
    from app import paths
    from scripts import skill_verdicts as SV
    vault = Path.home() / "obsidian"
    store = (Path.home() / "lloyd-data" / "_pipeline" / "skills" / "reviews"
             / "verdicts.jsonl")
    monkeypatch.setattr(paths, "VAULT_ROOT", vault)
    monkeypatch.setattr(SV, "DEFAULT_STORE", store)
    monkeypatch.setattr(SV, "DEFAULT_MIRROR", vault / _MIRROR_REL)
    rel = _MIRROR_REL
    assert store.is_file() and (vault / rel).is_file(), (
        f"{store} or its committed mirror {rel} is gone: the ledger or the nightly sync "
        "moved, and this node is about their relation, so re-measure before believing it")
    assert store.stat().st_size > B.WITNESS_MAX_BYTES, (
        f"the live store is {store.stat().st_size} bytes, under WITNESS_MAX_BYTES = "
        f"{B.WITNESS_MAX_BYTES}, so the over-bound branch this item is about no longer runs")
    import time
    for attempt in range(3):
        live_bytes = store.read_bytes()
        blob = subprocess.run(["git", "-C", str(vault), "show", f"HEAD:{rel}"],
                              capture_output=True, timeout=120).stdout
        assert blob, f"HEAD:{rel} is unreadable in the live vault"
        live_wc, blob_wc = _wc_of(live_bytes), _wc_of(blob)
        synced = blob_wc == live_wc
        # The lag arm's own definition, restated from the bytes rather than imported from the
        # code under test: behind on the line count, and holding no row the store lost.
        lag = (not synced
               and int(blob_wc.split()[0]) < int(live_wc.split()[0])
               and not (Counter(blob.split(b"\n")) - Counter(live_bytes.split(b"\n"))))
        probe = B._committed_mirror_blob(store)
        if (probe is not None) == (synced or lag):
            break
        time.sleep(2.0)  # an append or a rewrite landed between the two reads: re-read both
    # Counted once outside the message: a backslash inside an f-string's expression half is a
    # two-character sequence there, and a message that miscounts the rows it is reporting is
    # worse than no message.
    foreign = len(Counter(blob.split(b"\n")) - Counter(live_bytes.split(b"\n")))
    assert synced or lag, (
        f"the live pair is in neither accepted shape: store {live_wc} vs blob {blob_wc}, "
        f"`Counter(blob) - Counter(store)` has {foreign} row(s) the "
        "store no longer holds. Then None is the CORRECT answer and the guard is doing the job "
        "#1717 and #772 exist for — say so on #4840 rather than re-running this node")
    assert (probe is not None) == (synced or lag), (
        f"the probe and the bytes disagree at one instant: probe {probe!r}, store {live_wc}, "
        f"blob {blob_wc}, synced {synced}, lag {lag}. Either the arm regressed on real rows or "
        "a rewrite moved the file between the reads — re-run once before believing either")
    assert tuple(probe) == (rel, blob_wc), (
        f"the answer must name {rel} and quote the blob's own figure {blob_wc}, not the "
        f"store's {live_wc}")
    if lag:
        assert probe.live_wc == live_wc, (
            f"the lag answer must carry the store's reading so the note can quote it: carried "
            f"{probe.live_wc!r}, store read {live_wc} at the same instant")
    note = B._over_bound_extract_demand(store, item_id=4668)
    assert f"`git show HEAD:{rel} | wc -l -c`" in note, (
        f"the live demand still does not name the committed mirror: {note}")
    assert "backlog/data/" not in note, (
        f"the live demand orders an extract of bytes git holds: {note}")
    assert note.endswith("say so rather than ordering the store."), note


def test_the_lag_verdict_ignores_row_order_and_the_equal_figure_fast_path_is_untouched(
        tmp_path, isolated, monkeypatch):
    """#4840 clause 2: containment is about WHICH rows, not what order they arrived in.

    Two blobs holding the same 29,998 rows, same byte count, different orders, must give the
    same verdict. If one passed and the other did not, the arm would be reading position —
    and the real blob's order comes from sync-visit, not from the ledger, so it would be
    refused again. The second half is #4502's own contract: a byte-identical mirror and store
    must still get the plain 2-tuple and the synced note, untouched by this diff.
    """
    behind, vault, rel = _mirror_fixture(
        tmp_path, monkeypatch, store_body=_LAG_STORE, mirror_body=_LAG_BEHIND,
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
    first = B._committed_mirror_blob(B._witness_target(behind))
    assert first is not None, "the lagging blob was refused outright"
    permuted, vault2, rel2 = _lag_fixture(
        tmp_path / "permuted", monkeypatch, store_body=_LAG_STORE,
        mirror_body=_LAG_PERMUTED,
        siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
    second = B._committed_mirror_blob(B._witness_target(permuted))
    assert second is not None, (
        "the same 29,998 rows in a different order was refused, so the arm reads position")
    blob_a = _wc_of(_anchor_blob(vault, "HEAD", rel))
    blob_b = _wc_of(_anchor_blob(vault2, "HEAD", rel2))
    assert blob_a == blob_b, (
        f"the two fixtures' blobs stopped measuring alike ({blob_a} vs {blob_b}), so the "
        "comparison below is not the order-only comparison clause 2 asks for")
    assert (first[1], first.live_wc) == (second[1], second.live_wc), (
        f"two orders of one multiset must agree: {tuple(first)!r} vs {tuple(second)!r}")

    exact, vault3, rel3 = _lag_fixture(tmp_path / "exact", monkeypatch,
                                       mirror_body=_MIRROR_BODY)
    fast = B._committed_mirror_blob(B._witness_target(exact))
    assert fast == (rel3, _MIRROR_FIGURE), f"#4502's fast path changed shape: {fast!r}"
    assert not isinstance(fast, type(B._committed_mirror_blob(
        B._witness_target(behind)))), (
        "the synced answer became the lag carrier, so the caller would quote a store figure "
        "into the note #4502 wrote")
    synced = B._over_bound_extract_demand(exact, item_id=4840)
    assert f"`{_MIRROR_FIGURE}`" in synced and "the ledger holds" not in synced, (
        f"the synced note gained the lag wording: {synced}")


def test_a_mirror_holding_a_row_the_store_lost_is_refused_and_orders_todays_note(
        tmp_path, isolated, monkeypatch):
    """#4840 clause 3: the purpose the weakened gate still serves, in two shapes.

    A blob carrying a row the store no longer holds is the `LEDGER_LOST` / `DISAGREEING`
    shape #1717 and #772 exist to catch, and it is the only extra thing a lag can contain:
    here it is one row of exactly the same length, so the line count still reads "behind" and
    only the row content refuses. The second case is the other direction: a blob with a row
    COUNT the store cannot match, an extra copy of a row the store holds once, which the
    line-count guard stops without reading blob bytes at all. Both must emit the ladder note
    byte for byte, with its
    `backlog/data/` path and no `git show`: the demand a reader sees on a refused mirror is
    the demand #3942 shipped, which the four #3942 nodes above pin literally.
    """
    for name, body in (("foreign-row", _LAG_FOREIGN), ("ahead-by-duplicate", _LAG_AHEAD)):
        store, vault, rel = _lag_fixture(
            tmp_path / name, monkeypatch, store_body=_LAG_STORE, mirror_body=body,
            siblings=("2026-10-26.3362-reviews-verdicts.jsonl",))
        assert _wc_of(_anchor_blob(vault, "HEAD", rel)) != _wc_from_disk(store), (
            f"{name}: the blob measures the store, so what follows is the fast path, not a "
            "refusal")
        assert B._committed_mirror_blob(B._witness_target(store)) is None, (
            f"a {name} mirror was certified as a lag, so the reader is aimed at bytes that "
            "do not reproduce the figure")
        note = B._over_bound_extract_demand(store, item_id=4840)
        expected = _ladder_note(store, monkeypatch, item_id=4840)
        assert note == expected, f"{name}: {note!r}\n!=\n{expected!r}"
        assert "backlog/data/" in note and "git show" not in note, note


def test_the_lag_demand_prints_both_figures_and_the_blob_command_inside_the_budget(
        tmp_path, isolated, monkeypatch):
    """#4840 clause 4: what the lag note may say, and how long a store name may be.

    The lag note carries TWO figures, and the reason is #2954's: a reader handed only the
    blob's `29998 1379908` would be asked to prove a statement about a 30,000-row store from
    smaller bytes, and would publish an extract to do it. So this pins the command, both
    figures, the absence of any `backlog/data/` path, and the closing fallback — then prices
    the wording at store paths built HERE, not at pytest's basetemp depth, which is what left
    the refused round's budget unbounded. Measured at this fixture: 590 characters at
    production's 70, which is roomy's own form; 529 at 140 and 561 at 172, where the compact
    form has taken over; 600 at 211, exactly `CLAUSE_MAX_CHARS`; and 212 is refused outright,
    which is #3942's rung — the builder returns "" and the caller keeps the destination it
    had, the same rung `test_naming_the_blob_is_paid_for_out_of_the_note_budget_and_never_off_the_fallback`
    pins for the synced wording two hundred lines above.

    Both forms are pinned to the same content because the two differ only in prose: the
    figures, the command and the fallback must survive the switch, or a long store name
    silently drops the store's figure — which is the half the lag note exists to add.
    """
    store, vault, rel = _mirror_fixture(tmp_path, monkeypatch, store_body=_LAG_STORE,
                                       mirror_body=_LAG_BEHIND)
    blob, live = _wc_of(_anchor_blob(vault, "HEAD", rel)), _wc_from_disk(store)
    cmd = f"git show HEAD:{rel} | wc -l -c"
    assert len(_LAG_PROD_PATH) == 70, (
        "the budget below is priced against production's store path length, so the literal "
        f"is no longer what it says: {len(_LAG_PROD_PATH)}")
    assert len(str(store)) >= len(_LAG_PROD_PATH), (
        f"the fixture's own store path is {len(str(store))} characters, shorter than "
        "production's, so nothing here is testing the tighter case")

    def lagged(length: int) -> str:
        assert length >= len(_LAG_PROD_PATH), (
            f"{length} is not longer than the production path it is compared to")
        return B._mirror_blob_demand(f"/p/{'x' * (length - 3)}", rel, blob, live)

    roomy = lagged(70)
    assert "needs no extract" in roomy and "blob lags store" not in roomy, (
        f"the 70-character path is no longer roomy's own form: {roomy}")
    for length in (140, 172):
        got = lagged(length)
        assert got, f"the wording refused a {length}-character store path"
        assert "blob lags store" in got, f"{length} did not take the lag form: {got}"
    for got in (roomy, lagged(140), lagged(172)):
        assert len(got) <= B.CLAUSE_MAX_CHARS, (
            f"{len(got)} chars, past CLAUSE_MAX_CHARS = {B.CLAUSE_MAX_CHARS}: "
            "`clean_clauses` truncates from the end, and what would fall off is the fallback "
            "sentence — the failure #2382 and #3894 exist for")
        assert cmd in got, got
        assert f"`{blob}`" in got, f"the blob's own figure missing: {got}"
        assert f"`{live}`" in got, f"the store's figure missing: {got}"
        assert "backlog/data/" not in got, got
        assert got.endswith("say so rather than ordering the store."), got

    # The note is the store path plus a fixed sentence, so inside one form the note grows by
    # exactly what the name grows by. Across the two forms it does not: compact's prose is
    # shorter than roomy's, which is the point of having both.
    assert len(lagged(172)) - len(lagged(140)) == 32, (
        f"growing the store name by 32 changed the compact note by "
        f"{len(lagged(172)) - len(lagged(140))}, so the sentence is not fixed around the path")
    for length in (140, 172):
        assert set(_QUOTED_FIGURES.findall(lagged(length))) == \
            set(_QUOTED_FIGURES.findall(roomy)), (
            f"the compact form at {length} carries different quoted figures than roomy: a "
            "long store name would drop the store's reading, the one thing the lag note was "
            "added to print")

    assert lagged(211) and len(lagged(211)) == B.CLAUSE_MAX_CHARS, (
        f"the last affordable path is no longer 211 characters / "
        f"{B.CLAUSE_MAX_CHARS} chars: {len(lagged(211))}")
    assert lagged(212) == "", (
        "a store name the budget cannot afford was answered with a note anyway, so the "
        "caller would order an extract and then have its own clause truncated")
