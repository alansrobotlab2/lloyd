"""`scripts/automod/reanchor.py`: re-point line citations from a diff, on synthetic repos.

Every case builds a throwaway git repo under `tmp_path`, so nothing here reads the
checkout's own docs or history.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
from pathlib import Path

import pytest

from scripts.automod import reanchor as ra

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, env=ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, msg: str = "c") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def module(n_funcs: int = 6) -> str:
    out = ['"""mod."""', ""]
    for i in range(n_funcs):
        out += [f"def f{i}(x):", f"    return x + {i}  # body of f{i}", ""]
    return "\n".join(out) + "\n"


def write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def line_of(text: str, needle: str) -> int:
    return next(i for i, ln in enumerate(text.split("\n"), 1) if needle in ln)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    write(r, "pkg/mod.py", module())
    write(r, "pkg/other.py", module(3))
    write(r, "app/mod.py", module(2))          # a second `mod.py`: bare names are ambiguous
    src = module()
    f3, f4 = line_of(src, "def f3"), line_of(src, "def f4")
    write(r, "architecture/doc.md", "\n".join([
        "# Doc", "",
        f"`f3` (`pkg/mod.py:{f3}`) and its body `:{f3 + 1}`, range `pkg/mod.py:{f3}-{f4}`.",
        "Unchanged file: `pkg/other.py:4`. Above the insert: `pkg/mod.py:3`.",
        f"A link [f4](../pkg/mod.py#L{f4}) and a port line: the api on port `:{f4}`.",
        "",
    ]))
    write(r, "tests/test_pins.py", "\n".join([
        f'PINS = (("pkg/mod.py", {f3}, {f4}),)',
        f'# see pkg/mod.py:{f4} for f4',
        f'# bare: mod.py:{f3} with pkg/mod.py named in this paragraph',
        "",
    ]))
    commit(r, "base")
    return r


def insert_above_f3(repo: Path, n: int = 3) -> None:
    text = (repo / "pkg/mod.py").read_text()
    lines = text.split("\n")
    at = line_of(text, "def f3") - 1
    lines[at:at] = [f"# inserted {i}" for i in range(n)]
    (repo / "pkg/mod.py").write_text("\n".join(lines))


def test_an_insert_moves_every_citation_form_below_it(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    f3, f4 = line_of(src0, "def f3"), line_of(src0, "def f4")
    insert_above_f3(repo, 3)
    rep = ra.run(repo, base, None, apply=True)
    doc = (repo / "architecture/doc.md").read_text()
    pins = (repo / "tests/test_pins.py").read_text()
    assert f"`pkg/mod.py:{f3 + 3}`" in doc
    assert f"`:{f3 + 4}`" in doc                          # continuation
    assert f"`pkg/mod.py:{f3 + 3}-{f4 + 3}`" in doc       # range
    assert f"../pkg/mod.py#L{f4 + 3}" in doc              # markdown link
    assert "`pkg/mod.py:3`" in doc                        # above the insert: unchanged
    assert "`pkg/other.py:4`" in doc                      # file the diff did not change
    assert f"port `:{f4}`" in doc                         # endpoint line: never bound
    assert f'("pkg/mod.py", {f3 + 3}, {f4 + 3})' in pins  # tuple pin
    assert f"pkg/mod.py:{f4 + 3} for f4" in pins
    assert f"mod.py:{f3 + 3} with" in pins                # bare name bound by the paragraph
    assert not rep.blocking
    assert set(rep.files_written) == {"architecture/doc.md", "tests/test_pins.py"}


def test_dry_run_writes_nothing_and_check_fails(repo: Path, capsys):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo)
    before = (repo / "architecture/doc.md").read_text()
    assert ra.main(["--root", str(repo), "--base", base, "--check"]) == 1
    assert (repo / "architecture/doc.md").read_text() == before
    assert "would rewrite architecture/doc.md" in capsys.readouterr().out
    assert ra.main(["--root", str(repo), "--base", base, "--apply"]) == 0
    assert ra.main(["--root", str(repo), "--base", base, "--check"]) == 0


def test_apply_is_idempotent(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo, 2)
    first = ra.run(repo, base, None, apply=True)
    snap = {p: (repo / p).read_text() for p in ("architecture/doc.md", "tests/test_pins.py")}
    second = ra.run(repo, base, None, apply=True)
    assert first.rewrites and not second.rewrites and not second.files_written
    assert {p: (repo / p).read_text() for p in snap} == snap


def test_a_deleted_cited_line_is_reported_never_guessed(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    text = (repo / "pkg/mod.py").read_text()
    f3 = line_of(text, "def f3")
    (repo / "pkg/mod.py").write_text(text.replace("def f3(x):", "def f3_renamed(y):"))
    before = (repo / "architecture/doc.md").read_text()
    rep = ra.run(repo, base, None, apply=True)
    bad = [p for p in rep.blocking if p.citation.a == f3]
    assert bad and all("deleted or rewritten" in p.detail.reason for p in bad)
    assert bad[0].detail.old_text == "def f3(x):"
    assert "def f3_renamed(y):" in bad[0].detail.new_text
    doc = (repo / "architecture/doc.md").read_text()
    assert f"`pkg/mod.py:{f3}`" in doc and doc.count(f":{f3}") == before.count(f":{f3}")
    assert ra.main(["--root", str(repo), "--base", base, "--check"]) == 1


def test_a_citation_the_change_already_repointed_is_left_alone(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    f3 = line_of(src0, "def f3")
    insert_above_f3(repo, 3)
    doc = repo / "architecture/doc.md"
    doc.write_text(doc.read_text().replace(f"`pkg/mod.py:{f3}`)", f"`pkg/mod.py:{f3 + 3}`)"))
    rep = ra.run(repo, base, None, apply=True)
    text = doc.read_text()
    assert f"`pkg/mod.py:{f3 + 3}`)" in text and f"`pkg/mod.py:{f3 + 6}`" not in text
    assert rep.skipped_authored >= 1


def test_an_edited_line_keeps_rewriting_the_citation_it_carried_over(repo: Path):
    """Prose edited around an old citation does not make the citation authored."""
    base = git(repo, "rev-parse", "HEAD")
    f3 = line_of((repo / "pkg/mod.py").read_text(), "def f3")
    insert_above_f3(repo, 1)
    doc = repo / "architecture/doc.md"
    doc.write_text(doc.read_text().replace("`f3` (", "The function `f3` ("))
    ra.run(repo, base, None, apply=True)
    assert f"`pkg/mod.py:{f3 + 1}`" in doc.read_text()


def test_head_mode_reads_the_commit_and_maps_across_merged_branches(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    f1, f3, f5 = (line_of(src0, f"def f{i}") for i in (1, 3, 5))
    git(repo, "checkout", "-q", "-b", "a")
    insert_above_f3(repo, 2)
    commit(repo, "a")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "b")
    text = (repo / "pkg/mod.py").read_text().split("\n")
    text[f1 - 1:f1 - 1] = ["# b1", "# b2", "# b3", "# b4", "# b5"]   # above f1
    (repo / "pkg/mod.py").write_text("\n".join(text))
    commit(repo, "b")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "ma", "a")
    git(repo, "merge", "-q", "--no-ff", "-m", "mb", "b")
    head = git(repo, "rev-parse", "HEAD")
    rep = ra.run(repo, base, head, apply=False)
    moved = {(r.citation.citing, r.citation.a): r.new_a for r in rep.rewrites}
    assert moved[("architecture/doc.md", f3)] == f3 + 7
    final = (repo / "pkg/mod.py").read_text().split("\n")
    assert final[f3 + 7 - 1] == "def f3(x):"
    assert final[f5 + 7 - 1] == "def f5(x):"


def test_head_mode_refuses_to_apply_to_a_commit_that_is_not_checked_out(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo)
    commit(repo, "x")
    git(repo, "checkout", "-q", base)
    with pytest.raises(ra.ReanchorError):
        ra.run(repo, base, "main", apply=True)


def test_an_ambiguous_bare_name_is_a_note_not_a_rewrite(repo: Path):
    write(repo, "tests/test_bare.py", "# mod.py:9 says nothing about which mod.py\n")
    base = commit(repo, "bare")
    insert_above_f3(repo)
    rep = ra.run(repo, base, None, apply=True)
    notes = [p for p in rep.problems if p.citation.citing == "tests/test_bare.py"]
    assert notes and all(p.detail.advisory for p in notes)
    assert (repo / "tests/test_bare.py").read_text().startswith("# mod.py:9 ")


def test_a_number_already_past_the_end_is_advisory(repo: Path):
    write(repo, "architecture/far.md", "far `pkg/mod.py:%d`\n" % 99999)
    base = commit(repo, "far")
    insert_above_f3(repo)
    rep = ra.run(repo, base, None)
    far = [p for p in rep.problems if p.citation.citing == "architecture/far.md"]
    assert far and far[0].detail.advisory and not [p for p in rep.blocking
                                                    if p.citation.citing == "architecture/far.md"]


def test_a_renamed_file_is_reported(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "mv", "pkg/mod.py", "pkg/moved.py")
    rep = ra.run(repo, base, None, apply=True)
    assert any("renamed or deleted" in p.detail.reason for p in rep.blocking)
    assert not rep.files_written


def test_a_line_moved_inside_a_hunk_maps_only_on_exact_unique_text():
    old = ["a = 1", "def keep_me_here(x):", "b = 2"]
    new = ["a = 10", "def keep_me_here(x):", "b = 20", "c = 3"]
    lm = ra.LineMap([ra.Hunk(1, 3, 1, 4, old, new)], 10)
    assert lm.map(2) == 2
    assert isinstance(lm.map(1), ra.Unmapped)
    assert lm.map(5) == 6


# --------------------------------------------------------------------------- #
# the `static` rung's check and the implement prompt
# --------------------------------------------------------------------------- #

def _gate(monkeypatch, mode):
    from scripts.automod import gate as G
    monkeypatch.setattr(G, "_gate_cfg", lambda key, default: mode
                        if key == "stale_citations" else default)
    return G


def test_static_refuses_a_committed_diff_that_left_a_citation_stale(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo)
    head = commit(repo, "shift")
    G = _gate(monkeypatch, "enforce")
    before = git(repo, "status", "--porcelain")
    ok, detail, data = G._stale_citations_verdict(repo, base, head)
    assert ok is False
    assert f"python3 -m scripts.automod.reanchor --base {base[:12]} --apply" in detail
    assert data["stale_citations"]["stale"] > 0
    assert git(repo, "status", "--porcelain") == before       # read-only
    assert git(repo, "rev-parse", "HEAD") == head


def test_static_passes_once_the_round_ran_the_tool(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo)
    ra.run(repo, base, None, apply=True)
    head = commit(repo, "shift + reanchor")
    G = _gate(monkeypatch, "enforce")
    ok, _detail, data = G._stale_citations_verdict(repo, base, head)
    assert ok is True and data["stale_citations"]["stale"] == 0


def test_an_unmappable_citation_is_named_but_never_refuses(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    text = (repo / "pkg/mod.py").read_text()
    (repo / "pkg/mod.py").write_text(text.replace("def f3(x):", "def f3_renamed(y):"))
    head = commit(repo, "rewrite the cited line")
    G = _gate(monkeypatch, "enforce")
    ok, detail, data = G._stale_citations_verdict(repo, base, head)
    assert ok is True and "hand re-point" in detail
    assert data["stale_citations"]["unmapped"] >= 1


def test_advisory_records_and_off_skips(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    insert_above_f3(repo)
    head = commit(repo, "shift")
    ok, detail, _ = _gate(monkeypatch, "advisory")._stale_citations_verdict(repo, base, head)
    assert ok is True and detail.startswith("advisory:")
    assert _gate(monkeypatch, "off")._stale_citations_verdict(repo, base, head) is None


def test_a_check_that_cannot_run_passes_unevaluated(tmp_path: Path, monkeypatch):
    G = _gate(monkeypatch, "enforce")
    ok, _detail, data = G._stale_citations_verdict(tmp_path, "deadbeef", "HEAD")
    assert ok is True and data["stale_citations"]["status"] == "unevaluated"


def test_the_shipped_config_enforces_and_the_prompt_names_the_command():
    import yaml
    from workers.sources import autocode
    root = Path(__file__).resolve().parent.parent
    cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["automod"]["gate"]["stale_citations"] == "enforce"
    assert "python3 -m scripts.automod.reanchor --apply" in " ".join(autocode.PROMPT.split())


def test_rails_scope_leaves_an_ordinary_tests_unpaired_prose_and_all_moves_it(repo: Path):
    src = (repo / "pkg/mod.py").read_text()
    f5 = line_of(src, "def f5")
    write(repo, "tests/test_plain.py", f"# plain prose: pkg/mod.py:{f5}\n")
    write(repo, "tests/test_x_doc_claims.py", f"PIN = 'pkg/mod.py:{f5 + 1}'\n")
    base = commit(repo, "more cites")
    insert_above_f3(repo, 2)
    rep = ra.run(repo, base, None, apply=True)
    assert (repo / "tests/test_plain.py").read_text() == f"# plain prose: pkg/mod.py:{f5}\n"
    assert rep.left_out_of_scope == 1
    assert (repo / "tests/test_x_doc_claims.py").read_text() == f"PIN = 'pkg/mod.py:{f5 + 3}'\n"
    ra.run(repo, base, None, apply=True, scope="all")
    assert (repo / "tests/test_plain.py").read_text() == f"# plain prose: pkg/mod.py:{f5 + 2}\n"


def test_mechanical_lines_name_exactly_the_lines_the_tool_rewrote(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    f4 = line_of(src0, "def f4")
    insert_above_f3(repo, 3)
    ra.run(repo, base, None, apply=True)
    pins = repo / "tests/test_pins.py"
    # A hand re-point that does NOT match the map is not mechanical.
    pins.write_text(pins.read_text().replace(f"pkg/mod.py:{f4 + 3} for f4", f"pkg/mod.py:{f4 + 9} for f4"))
    mech = ra.mechanical_lines(repo, base)
    head_lines = pins.read_text().split("\n")
    got = {head_lines[j - 1] for _i, j in mech.get("tests/test_pins.py", set())}
    assert any(ln.startswith("PINS = ") for ln in got)
    assert not any("for f4" in ln for ln in got)
    doc_lines = (repo / "architecture/doc.md").read_text().split("\n")
    assert {doc_lines[j - 1] for _i, j in mech["architecture/doc.md"]} >= {
        ln for ln in doc_lines if "pkg/mod.py:" in ln and "`pkg/mod.py:3`" not in ln}


def test_a_module_comment_moves_only_when_a_rail_pins_the_same_line(repo: Path):
    src = (repo / "pkg/mod.py").read_text()
    f4, f5 = line_of(src, "def f4"), line_of(src, "def f5")
    write(repo, "pkg/other.py", module(3) + f"# see pkg/mod.py:{f4} and pkg/mod.py:{f5}\n")
    base = commit(repo, "module comments")
    insert_above_f3(repo, 1)
    ra.run(repo, base, None, apply=True)
    tail = (repo / "pkg/other.py").read_text().splitlines()[-1]
    assert tail == f"# see pkg/mod.py:{f4 + 1} and pkg/mod.py:{f5}"   # f4 is pinned by the doc



def test_a_bare_integer_pin_beside_a_moved_citation_is_named_not_rewritten(repo: Path):
    write(repo, "pkg/big.py", "\n".join(f"v{i} = {i}" for i in range(1, 300)) + "\n")
    write(repo, "tests/test_y_doc_claims.py", "\n".join([
        "def test_pin():",
        '    """`pkg/big.py:%d` is v150."""' % 150,
        "    assert [150] == [150]",
        "", "def test_other():", "    assert 150 == 150", ""]))
    base = commit(repo, "integer pin")
    big = (repo / "pkg/big.py").read_text().split("\n")
    (repo / "pkg/big.py").write_text("\n".join(["v0 = 0"] + big))
    rep = ra.run(repo, base, None, apply=True)
    text = (repo / "tests/test_y_doc_claims.py").read_text()
    assert "`pkg/big.py:%d`" % 151 in text and "assert [150] == [150]" in text
    notes = [p for p in rep.problems if p.citation.form == "integer"]
    assert [p.citation.lineno for p in notes] == [3, 3]     # two tokens, one function only
    assert all(p.detail.advisory for p in notes)


# --------------------------------------------------------------------------- #
# A number an earlier commit of the same change wrote, and frozen citations
# (round SM_20261225_012135, 2026-12-24: `static` asked for a re-point `review`
# refused, and the round's way out left every number it had moved 14 lines off).
# --------------------------------------------------------------------------- #

def test_a_second_run_repoints_what_the_first_run_wrote_when_the_code_moves_again(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    f3 = line_of((repo / "pkg/mod.py").read_text(), "def f3")
    insert_above_f3(repo, 3)
    ra.run(repo, base, None, apply=True)
    commit(repo, "first gate: shift + reanchor")
    insert_above_f3(repo, 2)                        # the fix the refusal asked for
    rep = ra.run(repo, base, None, apply=True)
    doc = (repo / "architecture/doc.md").read_text()
    assert f"`pkg/mod.py:{f3 + 5}`)" in doc and f"`pkg/mod.py:{f3 + 3}`)" not in doc
    assert f"`:{f3 + 6}`" in doc                    # the continuation followed too
    assert rep.rewrites and {r.why for r in rep.rewrites} == {"renumbered"}
    assert not ra.run(repo, base, None, apply=True).rewrites       # and it is settled


def test_code_put_back_takes_the_numbers_back_with_it(repo: Path, monkeypatch):
    """The round's own sequence: re-anchor, then move the code so nothing above shifts."""
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    snap = {p: (repo / p).read_text() for p in ("architecture/doc.md", "tests/test_pins.py")}
    insert_above_f3(repo, 3)
    ra.run(repo, base, None, apply=True)
    commit(repo, "first gate")
    (repo / "pkg/mod.py").write_text(src0 + "\n# the same lines, at the end instead\n")
    head = commit(repo, "second gate: code moved, citations not")
    ok, detail, data = _gate(monkeypatch, "enforce")._stale_citations_verdict(repo, base, head)
    assert ok is False and "earlier commit of this round" in detail
    assert data["stale_citations"]["renumbered"] == data["stale_citations"]["stale"] > 0
    ra.run(repo, base, None, apply=True)
    assert {p: (repo / p).read_text() for p in snap} == snap
    head = commit(repo, "reanchor again")
    ok, _detail, _data = _gate(monkeypatch, "enforce")._stale_citations_verdict(repo, base, head)
    assert ok is True


def test_a_number_no_commit_of_the_change_explains_is_left_as_typed(repo: Path):
    base = git(repo, "rev-parse", "HEAD")
    f3 = line_of((repo / "pkg/mod.py").read_text(), "def f3")
    insert_above_f3(repo, 3)
    doc = repo / "architecture/doc.md"
    doc.write_text(doc.read_text().replace(f"`pkg/mod.py:{f3}`)", f"`pkg/mod.py:{f3 + 9}`)"))
    commit(repo, "shift, and one citation re-pointed by hand")
    rep = ra.run(repo, base, None, apply=True)
    assert f"`pkg/mod.py:{f3 + 9}`)" in doc.read_text()
    notes = [p for p in rep.problems if "typed by hand" in p.detail.reason]
    assert notes and all(p.detail.advisory for p in notes) and not rep.blocking


def test_a_frozen_citation_never_moves_and_is_never_asked_for(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    src0 = (repo / "pkg/mod.py").read_text()
    f3, f4 = line_of(src0, "def f3"), line_of(src0, "def f4")
    monkeypatch.setattr(ra, "FROZEN_CITATIONS", (("architecture/doc.md", "pkg/mod.py", f3),))
    insert_above_f3(repo, 3)
    rep = ra.run(repo, base, None, apply=True)
    doc = (repo / "architecture/doc.md").read_text()
    assert f"`pkg/mod.py:{f3}`)" in doc and f"`pkg/mod.py:{f3}-{f4}`" in doc
    assert f"`:{f3 + 4}`" in doc                    # its unfrozen neighbour still moved
    assert rep.frozen == 2 and "2 frozen" in ra.format_report(rep, True)
    head = commit(repo, "shift + reanchor")
    ok, _detail, data = _gate(monkeypatch, "enforce")._stale_citations_verdict(repo, base, head)
    assert ok is True and data["stale_citations"]["frozen_left"] == 2


def test_a_frozen_citation_the_change_repointed_is_put_back(repo: Path, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    f3 = line_of((repo / "pkg/mod.py").read_text(), "def f3")
    monkeypatch.setattr(ra, "FROZEN_CITATIONS", (("architecture/doc.md", "pkg/mod.py", f3),))
    insert_above_f3(repo, 3)
    ra.run(repo, base, None, apply=True)
    doc = repo / "architecture/doc.md"
    doc.write_text(doc.read_text().replace(f"`pkg/mod.py:{f3}`)", f"`pkg/mod.py:{f3 + 3}`)"))
    head = commit(repo, "the dated number swept along with the rest")
    ok, detail, data = _gate(monkeypatch, "enforce")._stale_citations_verdict(repo, base, head)
    assert ok is False and "frozen citations" in detail
    assert data["stale_citations"]["frozen_repointed"] == 1
    rep = ra.run(repo, base, None, apply=True)
    assert [r.why for r in rep.rewrites] == ["frozen"]
    assert f"`pkg/mod.py:{f3}`)" in doc.read_text()


def test_every_shipped_frozen_row_still_names_a_citation_its_file_carries():
    """A row whose literal left its citing file freezes nothing and should go with it."""
    root = Path(__file__).resolve().parent.parent
    for pattern, target, line in ra.FROZEN_CITATIONS:
        assert (root / target).is_file(), f"{target} is gone; drop its FROZEN_CITATIONS rows"
        citing = sorted(p for p in root.glob(pattern) if p.is_file())
        assert citing, f"no file matches {pattern!r}"
        name = target.rsplit("/", 1)[-1]
        for p in citing:
            assert f"{name}:{line}" in p.read_text(encoding="utf-8", errors="replace"), (
                f"{p.relative_to(root)} no longer cites {name}:{line}; the row is dead")


def test_the_registrys_own_rows_are_frozen_as_citations_of_the_tool():
    """`("<path>", <N>)` is a citation form, so `--scope all` would re-point the rows."""
    for _pattern, target, line in ra.FROZEN_CITATIONS:
        row = ra.Citation(ra.REGISTRY_FILE, 1, 0, 0, target, line, None, (0, 0), None, "", "tuple")
        assert ra.is_frozen(row)
        assert not ra.is_frozen(dataclasses.replace(row, citing="tests/test_unrelated.py"))
