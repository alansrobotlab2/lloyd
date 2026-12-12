"""#5114 clause 3: the edit-batching corpus exists, and its checker can fail.

A corpus whose checker cannot go red is worse than no corpus: both arms pass, the
medians look clean, and the 82 catalog tokens get kept on the strength of a
measurement that was never capable of a negative result. So most of what is pinned
here is about the checker's two legs — untouched copy red, edited copy green — and
about the one thing the file tools need and the stateful tools never did: an address
for the disposable copy.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.autoresearch import edit_batching as EB
from scripts.autoresearch.common import load_bench_tasks

CHECKER = EB.REPO_ROOT / "eval/edit_batching/checks/check_edits.sh"


def cards() -> list[dict]:
    """The corpus through the loader the runner uses — `load_bench_tasks`' real reader."""
    return load_bench_tasks(EB.TASKS_DIR)


def expectations(card_id: str) -> list[tuple[str, str, str]]:
    path = EB.SEEDS_DIR / card_id / "expected.txt"
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        assert len(parts) == 3, f"{path}: malformed expectation line {line!r}"
        rows.append((parts[0], parts[1], parts[2]))
    return rows


def seeded_copy(parent: Path, card_id: str) -> Path:
    """A directory shaped like a fresh copy with this card seeded into it."""
    root = parent / "copy"
    (root / "edit_batching").mkdir(parents=True)
    shutil.copytree(EB.SEEDS_DIR / card_id, root / "edit_batching", dirs_exist_ok=True)
    return root


def run_checker(copy_root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(CHECKER)], cwd=copy_root,
                          env={**os.environ, "LLOYD_VAULT_ROOT": str(copy_root)},
                          capture_output=True, text=True, timeout=60)


def apply_expectations(copy_root: Path, card_id: str, only_first: bool = False) -> None:
    """Make the copy satisfy its own expectations: retire the `gone` tokens, add the `need`s.

    Deleting a retired token and appending the required one is how a checker test
    reaches "the edits happened" without an agent — and it is deliberate that this
    function never reads the card's prompt: if the checker's green leg could only be
    reached by replaying the prompt's own instructions, the checker and the card would
    be the same artifact and the pass rate would measure the corpus.
    """
    done = 0
    for kind, file, token in expectations(card_id):
        target = copy_root / "edit_batching" / file
        text = target.read_text(encoding="utf-8")
        if kind == "gone":
            target.write_text(text.replace(token, "REPLACED"), encoding="utf-8")
        elif not only_first or done == 0:
            target.write_text(text + f"\n{token}\n", encoding="utf-8")
            done += 1


# --- the corpus's shape ----------------------------------------------------------


def test_the_corpus_has_at_least_six_cards_and_every_one_is_a_runtime_write_card():
    loaded = cards()
    assert len(loaded) >= 6, (
        f"#5114 requires at least 6 edit-batching cards; {len(loaded)} in "
        f"{EB.TASKS_DIR} — the count is what makes a median meaningful")
    for card in loaded:
        assert card.get("requires_runtime") is True, (
            f"{card.get('id')}: a card that does not declare `requires_runtime: true` "
            "is filtered out of every runtime run and would be silently unmeasured")
        assert "edit_batching" in (card.get("writes") or []), (
            f"{card.get('id')}: without a `writes:` scope the aggregator refuses every "
            "Edit and the trial measures a refusal")
        assert (EB.SEEDS_DIR / str(card.get("id"))).is_dir(), (
            f"{card.get('id')}: declares seeds at eval/edit_batching/seeds/"
            f"{card.get('id')}, which is not a directory")
        assert str(CHECKER.relative_to(EB.REPO_ROOT)) in json_free_checks(card), (
            f"{card.get('id')}: no side_effect_checks entry pointing at the shared "
            "checker, so nothing would grade its copy")


def json_free_checks(card: dict) -> list[str]:
    """`side_effect_checks` as plain strings — the field is a list of repo-relative paths."""
    return [str(c) for c in (card.get("side_effect_checks") or [])]


CANARY = "KEEP_ME"


def real_hunks(card_id: str) -> list[tuple[str, str, str]]:
    """`need` assertions that are not the canary — the changes the card actually asks for."""
    return [r for r in expectations(card_id)
            if r[0] == "need" and r[2] != CANARY]


def canary_lines(card_id: str) -> list[tuple[str, str, str]]:
    return [r for r in expectations(card_id)
            if r[0] == "need" and r[2] == CANARY]


def test_every_card_needs_at_least_two_hunks():
    loaded = cards()
    for card in loaded:
        need = real_hunks(str(card["id"]))
        assert len(need) >= 2, (
            f"{card['id']}: {len(need)} required change(s); a card with one hunk cannot "
            "tell a model that batches from one that does not, which is the whole "
            "reason for the corpus. The count excludes the canary line, which is not "
            "a change the card asks for")


def test_every_edited_file_carries_a_canary_its_expectation_file_asserts():
    """A card must fail the trial that rewrites its file instead of editing it (#5114).

    Every seed carried an untouched line — `unrelated = KEEP_ME` in two cards,
    `keep = UNCHANGED` in the rest — and no `expected.txt` asserted any of them, so a
    model that replaced a whole file with `Write` (dropping the lines the card never
    mentioned) passed the card exactly as one that made the named edits did. The pass
    rate is then blind to the destructive-but-correct path, and the whole arm
    comparison rests on turn counts alone — the shape where the cheaper-looking arm
    wins by being reckless. One asserted canary per edited file makes the drop a fail.
    """
    for card in cards():
        card_id = str(card["id"])
        edited = {f for kind, f, _ in expectations(card_id) if kind == "need"}
        asserted = {f for _, f, _ in canary_lines(card_id)}
        assert edited, f"{card_id}: no `need` assertion, so the card grades nothing"
        assert asserted == edited, (
            f"{card_id}: files with a required change but no asserted {CANARY} canary "
            f"{sorted(edited - asserted)} — a wholesale rewrite of those files would "
            "pass; canaries asserted on files the card never edits "
            f"{sorted(asserted - edited)} would only ever pass")
        for file in sorted(edited):
            seeded = (EB.SEEDS_DIR / card_id / file).read_text(encoding="utf-8")
            assert CANARY in seeded, (
                f"{card_id}/{file}: expected.txt asserts {CANARY} but the seed does not "
                "carry it, so the card is unwinnable and every arm fails identically")


def test_the_corpus_covers_both_the_same_file_multi_hunk_and_the_cross_file_shapes():
    same_file = cross_file = None
    for card in cards():
        files = {f for kind, f, _ in expectations(str(card["id"])) if kind == "need"}
        need_count = sum(1 for kind, _, _ in expectations(str(card["id"]))
                         if kind == "need")
        if len(files) == 1 and need_count >= 2:
            same_file = card["id"]
        if len(files) >= 2:
            cross_file = card["id"]
    assert same_file, ("no card puts >=2 hunks in ONE file; `edits` is a per-file "
                       "property, so without this shape nothing in the corpus can show "
                       "it working")
    assert cross_file, ("no card spans >=2 files; without that shape a batching result "
                        "would be reported as a general win for the field when the "
                        "field cannot help across files at all")


def test_every_card_addresses_the_copy_it_will_be_graded_in():
    for card in cards():
        assert EB.EB_FIXTURE_TOKEN in str(card.get("prompt")), (
            f"{card['id']}: the prompt never names the copy. `Edit` resolves a path as "
            "given, so unlike a card writing through `vault_write` it cannot find its "
            "files without the placeholder the runner substitutes")


# --- the checker's two legs ------------------------------------------------------


def test_an_untouched_seeded_copy_fails_the_checker_for_every_card():
    """The red leg. Without it both arms pass by doing nothing."""
    for card in cards():
        copy_root = seeded_copy(Path(tempfile.mkdtemp(prefix="eb_red_")), str(card["id"]))
        result = run_checker(copy_root)
        assert result.returncode != 0, (
            f"{card['id']}: the checker passed a copy nobody edited — "
            "every arm would pass, and the pass rate would be a measurement of the "
            "checker. stderr: " + result.stderr[:200])


def test_an_edited_copy_passes_the_checker_for_every_card():
    """The green leg. Without it the card is ungradeable and no arm can win."""
    for card in cards():
        copy_root = seeded_copy(Path(tempfile.mkdtemp(prefix="eb_green_")), str(card["id"]))
        apply_expectations(copy_root, str(card["id"]))
        result = run_checker(copy_root)
        assert result.returncode == 0, (
            f"{card['id']}: the checker failed a copy that meets its own expectations. "
            "stderr: " + result.stderr[:200])


def test_a_partially_edited_copy_fails_the_checker():
    """A batch that stopped early must not pass — that is the trial the bench is for.

    Without this leg the checker could be satisfied by the first hunk alone (a `need`
    on an OR of tokens, say) and a truncated batch would land as a pass, which is the
    precise outcome that would keep the field on false evidence.
    """
    for card in cards():
        copy_root = seeded_copy(Path(tempfile.mkdtemp(prefix="eb_partial_")), str(card["id"]))
        for kind, file, token in expectations(str(card["id"])):
            if kind == "need":
                target = copy_root / "edit_batching" / file
                target.write_text(target.read_text(encoding="utf-8") + f"\n{token}\n",
                                  encoding="utf-8")
        result = run_checker(copy_root)
        assert result.returncode != 0, (
            f"{card['id']}: the checker passed a copy with the required tokens added "
            "but the retired ones left in place")


def rewrite_whole_file(copy_root: Path, card_id: str, keep_canary: bool) -> None:
    """Replace each edited file with the target state alone — what a `Write` would leave.

    Only the tokens the card asks for survive: the retired ones are gone and so is every
    line the card never named, which is exactly the difference between editing a named
    region and replacing a file.
    """
    for file in sorted({f for kind, f, _ in expectations(card_id) if kind == "need"}):
        target = copy_root / "edit_batching" / file
        body = [f"{token}\n"
                for kind, f, token in expectations(card_id)
                if kind == "need" and f == file and token != CANARY]
        if keep_canary:
            body.append(f"canary = {CANARY}\n")
        target.write_text("".join(body), encoding="utf-8")


def test_a_wholesale_rewrite_that_drops_the_canary_fails_every_card():
    """The canary has teeth: `Write` over `Edit` is a fail, not a faster pass.

    Before #5114 the same rewrite passed every card, so the pass rate could not tell a
    model that batched four targeted edits from one that blew the file away and typed
    the result — the arm that won on turns could have been winning on destruction. The
    paired node below is the control: the identical rewrite that keeps the canary
    passes, so what fails here is the dropped line and nothing else.
    """
    for card in cards():
        copy_root = seeded_copy(Path(tempfile.mkdtemp(prefix="eb_clobber_")),
                                str(card["id"]))
        rewrite_whole_file(copy_root, str(card["id"]), keep_canary=False)
        result = run_checker(copy_root)
        assert result.returncode != 0, (
            f"{card['id']}: the checker passed a copy whose file was replaced wholesale, "
            f"so a `Write` that dropped the {CANARY} line would score as an edit")
        assert CANARY in (result.stderr + result.stdout), (
            f"{card['id']}: the failure does not name {CANARY}, so a reader cannot tell "
            "the dropped canary from a missing change")


def test_a_wholesale_rewrite_that_keeps_the_canary_passes():
    """The control for the node above: only the canary distinguishes them."""
    for card in cards():
        copy_root = seeded_copy(Path(tempfile.mkdtemp(prefix="eb_clobber_ok_")),
                                str(card["id"]))
        rewrite_whole_file(copy_root, str(card["id"]), keep_canary=True)
        result = run_checker(copy_root)
        assert result.returncode == 0, (
            f"{card['id']}: a copy holding every required token plus the canary still "
            "failed, so the canary is not the only thing the checker looks at: "
            + result.stderr[:200])


def test_a_copy_with_no_expectation_file_fails_the_checker():
    """A card that checks nothing must fail rather than pass — a vacuous check is a red instrument."""
    copy_root = Path(tempfile.mkdtemp(prefix="eb_nospec_")) / "copy"
    (copy_root / "edit_batching").mkdir(parents=True)
    assert run_checker(copy_root).returncode != 0


# --- the fixture halves the file tools need --------------------------------------


def test_seeding_lands_the_cards_files_in_the_copy_but_not_the_answer_key(tmp_path):
    fixture = SimpleNamespace(vault=tmp_path / "obsidian")
    fixture.vault.mkdir(parents=True)
    files = EB.seed_edit_batching_fixture(
        {"id": "eb_samefile_pin_rename",
         "seeds": "eval/edit_batching/seeds/eb_samefile_pin_rename"},
        fixture, repo_root=EB.REPO_ROOT)
    assert "pin.cfg" in files and "renames.txt" in files
    assert (fixture.vault / "edit_batching" / "pin.cfg").is_file()
    # The key is the trial's grading contract, and the card's prompt names the very
    # directory these files sit in, so a key copied beside them is a key the model can
    # `cat` without looking for it. It belongs to the verifier only.
    assert "expected.txt" not in files, (
        "the answer key was seeded into the workspace the trial edits — the trial's "
        "prompt names that directory, so the tokens it is graded on writing are one "
        "`cat` away")
    assert not (fixture.vault / "edit_batching" / "expected.txt").exists()
    staged = fixture.vault / EB.GRADING_DIR_NAME / "expected.txt"
    assert staged.is_file(), (
        "the key left the workspace and never arrived where the checker looks, so "
        "every card would fail its own oracle")
    from app.harness import bench_corpus
    assert bench_corpus.deny_reason("Read", {"file_path": str(staged)}), (
        "the staged key is not under a grading-corpus root, so staging it out of the "
        "workspace moved the file and closed nothing")
    assert bench_corpus.deny_reason("Bash", {
        "command": f"cat {staged}", "cwd": str(fixture.vault)})
    assert EB.seed_edit_batching_fixture({"id": "no_seeds_card"}, fixture,
                                         repo_root=EB.REPO_ROOT) == []


def test_seeding_refuses_to_write_into_the_live_vault(tmp_path):
    from app.paths import VAULT_ROOT
    with pytest.raises(RuntimeError) as exc:
        EB.seed_edit_batching_fixture(
            {"id": "eb_samefile_pin_rename",
             "seeds": "eval/edit_batching/seeds/eb_samefile_pin_rename"},
            SimpleNamespace(vault=VAULT_ROOT), repo_root=EB.REPO_ROOT)
    assert "live vault" in str(exc.value), (
        "a seeder whose only guard was `the caller passed a fixture` edits Alan's vault "
        "the first time a caller is confused")


def test_seeding_refuses_a_card_that_names_no_seed_directory(tmp_path):
    fixture = SimpleNamespace(vault=tmp_path / "obsidian")
    fixture.vault.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        EB.seed_edit_batching_fixture({"id": "ghost", "seeds": "eval/edit_batching/"
                                       "seeds/ghost"}, fixture, repo_root=EB.REPO_ROOT)


def test_the_placeholder_is_replaced_by_the_copies_vault_directory(tmp_path):
    fixture = SimpleNamespace(vault=tmp_path / "obsidian")
    out = EB.render_fixture_prompt("edit {fixture_root}/edit_batching/pin.cfg", fixture)
    assert "{fixture_root}" not in out
    assert str(Path(fixture.vault).resolve()) in out
