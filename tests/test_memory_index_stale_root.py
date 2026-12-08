"""#4989 — the validator reports topic files sitting in the vault's mis-rooted `memory/topics/`.

The loaders read exactly one topic root: `app/memory_ceiling.MEMORIES_DIR /
TOPICS_SUBDIR`, which is `<vault>/lloyd/memory/<slug>.md` (`app/memory_ceiling.py`:
`MEMORIES_DIR = vault_root() / "lloyd"`, `TOPICS_SUBDIR = "memory"`, `topic_path()`). A
session writing a durable note by literal vault path lands it at `<vault>/memory/topics/
<slug>.md` instead — the same path with the `lloyd/` segment dropped and a `topics/`
segment added — and nothing reads it, nothing validates it, and nothing deletes it.

That is not hypothetical: the root has been hand-cleaned twice in six days, `4c448d17b`
(2026-12-01, #4760) and `4dcc27618` (2026-12-06, #4942), with vault `b73362798`
(autonomy-data-pipeline, 2026-12-04, +53 lines at `memory/topics/an-over-cap-skill-
spills-into-the-tail-of.md`) re-dirtying it between them. `memory/audit/writes.jsonl`
names the writers as two ordinary vault-write lanes: session
`20261204_063618_autocode_c5ea` (3,183 B at 2026-12-04T15:14:37Z) and autonomy `run_24` of session
`20261204_093249_autonomy_88e7` (3,247 B, chained off the first's post_sha256).

Before this item the read side was blind in three ways at once. `check()`'s topic scan
walked `root / TOPICS_SUBDIR` only, so a mis-rooted file was counted by no instrument;
`scripts/util/orphan_topic_findings.py` reads `lloyd/memory` through git, so it could not
see it either; and a clean `git ls-files memory/topics/` is not proof of absence, because
after #4942's delete the directory still sits on disk as an UNTRACKED EMPTY directory —
git has no representation for an empty directory, so the check a human would run reports
nothing while the root is present and one write away from being populated again. Hence
this arm is a filesystem scan, and the fixture below reproduces that exact state (the
directory present, holding nothing) as the passing case.

The nodes are all fixture-driven except the last, which reads the live vault and is
marked `live_vault` for the reason `pytest.ini` gives. The gate deselects that marker, so
the live root's clean verdict is pinned in here two ways: by the empty-directory fixture
— the live root's shape today, measured as the same code path — and by the explicit run
recorded on the item. `--mode structure` is asserted alongside the default `full` because
the dream-consolidation skill runs the validator in structure mode.

Run: .venvs/lloyd/bin/python -m pytest tests/test_memory_index_stale_root.py
     .venvs/lloyd/bin/python -m pytest tests/test_memory_index_stale_root.py -m live_vault
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "memory" / "validate_memory_index.py"


def _vmi():
    """The validator as an importable module, by path — the way it loads its own sibling."""
    spec = importlib.util.spec_from_file_location("validate_memory_index_stale_root", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _hooked_root(tmp_path) -> Path:
    """The smallest root that is legal in BOTH modes: one index line, one topic file.

    Copied in shape from `tests/test_memory_index_cap.py::_hooked_root`, and deliberately
    clean in `full` as well as `structure` for the same reason that file gives: a node that
    drops one bad file into it can attribute the failure to that file alone, so the passing
    case and the failing case are measured on the same tree.
    """
    root = tmp_path / "lloyd"
    (root / "memory").mkdir(parents=True)
    (root / "MEMORY.md").write_text(
        "---\ntype: note\n---\n\n# Lloyd Long-Term Memory\n\n"
        "## Infra\n- [project] **Hooked rule.** A linked detail is a readable one."
        " → topics/hooked-rule\n",
        encoding="utf-8")
    (root / "memory" / "hooked-rule.md").write_text("# Hooked rule\ndetail\n",
                                                    encoding="utf-8")
    return root


def _plant_stale(root: Path, slug: str = "x") -> Path:
    """Write `<vault>/memory/topics/<slug>.md` — the mis-rooted shape, beside `root`."""
    stale = root.parent / "memory" / "topics"
    stale.mkdir(parents=True, exist_ok=True)
    f = stale / f"{slug}.md"
    f.write_text("---\ntype: note\n---\n\n# Stale\n\nA note no loader reads.\n",
                 encoding="utf-8")
    return f


def _stale_errors(report: dict) -> list[str]:
    """The findings this arm adds — selected by the path they name, not by a count."""
    return [e for e in report["errors"] if "memory/topics/" in e]


def test_a_planted_mis_rooted_topic_file_fails_and_names_its_path(tmp_path, capsys):
    """Clauses 4 and 5: a decoy beside a valid index makes the CLI exit 1 and is named.

    This is the positive half of the acceptance check, and it was FALSE before this change:
    triage ran the same planted tree on 2026-12-07 and the CLI printed `OK: … 0 unlinked`
    with exit 0 while the decoy sat on disk. The asserts, in order:

      * `check()` adds exactly ONE error, and it names the stale file by its
        vault-relative path `memory/topics/x.md` — the spelling a human deletes from, with
        the absolute path and the live root both in the same line;
      * `ok` is False and `main()` returns 1, which is the property the nightly acts on:
        the dream-consolidation skill refuses to call its pass done on exit 1;
      * the finding fires in `structure` mode too, which is the mode that skill runs, and
        in `full` mode as well;
      * the count is in the machine-readable report, so `--json` sees it without parsing
        prose;
      * and the same tree with nothing planted exits 0, so the failure above is the decoy
        and not the fixture.
    """
    root = _hooked_root(tmp_path)
    planted = _plant_stale(root)
    vmi = _vmi()

    r = vmi.check(root, ceiling=100_000, mode="structure")
    stale = _stale_errors(r)
    assert len(stale) == 1, f"expected exactly one stale finding: {r['errors']}"
    assert "memory/topics/x.md" in stale[0], stale[0]
    assert str(planted) in stale[0], (
        f"the finding does not carry the absolute path a script would act on: {stale[0]}")
    assert not r["ok"], r
    assert r["stale_topic_files"] == 1, r

    for mode in ("full", "structure"):
        assert vmi.main(["--root", str(root), "--mode", mode, "--ceiling", "100000"]) == 1
    out = capsys.readouterr().out
    assert "memory/topics/x.md" in out, out

    clean = _hooked_root(tmp_path / "clean")
    for mode in ("full", "structure"):
        assert vmi.main(["--root", str(clean), "--mode", mode, "--ceiling", "100000"]) == 0


def test_every_stale_file_is_named_once_and_the_real_topic_file_is_not(tmp_path):
    """Clause 4: ONE error per `*.md` under the stale root, and no collateral findings.

    Two planted files must produce two findings naming each — a single aggregated line
    would leave the operator to find them — and the legitimate topic file under
    `lloyd/memory/` must stay out of the output, which is the property that keeps this arm
    from doubling every existing finding onto the mis-rooted copy. The error TOTAL is
    asserted too, so the arm cannot silently acquire a second finding per file.
    """
    root = _hooked_root(tmp_path)
    _plant_stale(root, "alpha-rule")
    _plant_stale(root, "beta-rule")
    vmi = _vmi()

    r = vmi.check(root, ceiling=100_000, mode="structure")
    stale = _stale_errors(r)
    assert len(stale) == 2, stale
    assert sum("memory/topics/alpha-rule.md" in e for e in stale) == 1, stale
    assert sum("memory/topics/beta-rule.md" in e for e in stale) == 1, stale
    assert r["stale_topic_files"] == 2, r
    assert len(r["errors"]) == 2, (
        f"the stale arm contributed more than one finding per file: {r['errors']}")
    assert not any("hooked-rule" in e for e in r["errors"]), (
        f"the linked topic file under lloyd/memory/ was reported too: {r['errors']}")


def test_a_stale_root_that_holds_no_markdown_is_not_a_finding(tmp_path, capsys):
    """The live vault's ACTUAL shape today, pinned as the passing case.

    After #4942's delete, `~/obsidian/memory/topics/` still exists on disk as an untracked
    EMPTY directory (`git ls-files memory/topics/` is empty and so is the directory, and git
    cannot see the directory either way). An arm that fired on the directory's mere
    existence would be red on the live vault the night it shipped and would then be
    silenced by a grandfather list — the failure mode this whole item exists to avoid. So
    what is counted is `*.md`, and the empty directory must be invisible to the arm while
    remaining visible to the operator: `os.path.isdir` is not a finding, a file is.
    """
    root = _hooked_root(tmp_path)
    stale_dir = root.parent / "memory" / "topics"
    stale_dir.mkdir(parents=True)
    (stale_dir / "not-markdown.json").write_text("{}\n", encoding="utf-8")
    vmi = _vmi()

    r = vmi.check(root, ceiling=100_000, mode="structure")
    assert _stale_errors(r) == [], r["errors"]
    assert r["stale_topic_files"] == 0, r
    assert r["ok"], r["errors"]
    assert vmi.main(["--root", str(root), "--mode", "structure",
                     "--ceiling", "100000"]) == 0
    out = capsys.readouterr().out
    assert "0 unlinked" in out, out
    assert "memory/topics" not in out, out


def test_a_tree_with_no_stale_directory_at_all_still_passes(tmp_path):
    """The arm reports absence as zero, not as an error about a missing directory.

    The ordinary fixture — a memory root with no sibling `memory/` directory whatsoever —
    is what most `--root` overlays in this repo look like (a `tmp_path/lloyd` with one
    topic file and nothing beside it). A scan that raised, or that reported the directory
    it could not find, would redden every caller that ever passes an overlay.
    """
    root = _hooked_root(tmp_path)
    assert not (root.parent / "memory").exists()
    vmi = _vmi()
    r = vmi.check(root, ceiling=100_000, mode="structure")
    assert r["stale_topic_files"] == 0, r
    assert r["ok"], r["errors"]


def test_a_stale_copy_beside_a_genuine_orphan_is_two_findings_not_one(tmp_path):
    """The stale arm and #2399's unlinked arm are independent, and neither absorbs the other.

    The same note in both places — a writer that mis-rooted a file and then hooked the real
    one — is the state a partial repair leaves behind. The genuine orphan must still be
    reported by the unlinked arm (it is what loses a rule from every prompt), and the
    mis-rooted copy must still be reported by this one; `topic_files` keeps counting only
    the loader's root, so the mis-rooted copy never inflates the denominator the index
    tightness is read against.
    """
    root = _hooked_root(tmp_path)
    _plant_stale(root, "hooked-rule")
    (root / "memory" / "second-rule.md").write_text("# Second\ndetail\n", encoding="utf-8")
    vmi = _vmi()

    r = vmi.check(root, ceiling=100_000, mode="structure")
    assert r["topic_files"] == 2, r
    assert r["topic_files_unlinked"] == 1, r
    assert r["unlinked_topic_files"] == ["second-rule"], r
    assert r["stale_topic_files"] == 1, r
    assert len(r["errors"]) == 2, r["errors"]
    assert not r["ok"]


@pytest.mark.live_vault
def test_the_live_vault_reports_no_stale_root_and_still_prints_zero_unlinked(capsys):
    """Clause 5's live half: over the real root the CLI still exits 0 with `0 unlinked`.

    The gate deselects this marker — a round home has no `~/obsidian` — so the run that
    answers it is explicit, and its output is recorded on the item. What it proves is that
    the new arm did not turn a clean vault red: `~/obsidian/memory/topics/` is present as an
    empty untracked directory after #4942's delete, which is exactly the state the
    empty-directory node above pins as passing, and the counts the live root printed before
    this change shipped (0 unlinked) are the counts it must still print. The node reads the
    live tree and asserts nothing about a number that a nightly writer legitimately moves,
    so it names no topic-file count — only the two properties the clause states.
    """
    from app import memory_ceiling as mc

    assert mc.MEMORIES_DIR.is_dir(), (
        f"{mc.MEMORIES_DIR} is the loader's memory root; without it this node proves "
        "nothing about the live vault")
    vmi = _vmi()
    rc = vmi.main(["--root", str(mc.MEMORIES_DIR)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "0 unlinked" in out, out
    assert "memory/topics" not in out, out
