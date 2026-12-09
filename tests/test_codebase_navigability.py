"""The navigability bench's scorer on a tree small enough to check by hand (#5039)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from eval.codebase_navigability import bench as B


def _tree(root: Path) -> Path:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "small.py").write_text("def helper():\n    return 1\n\n\nX = 3\n")
    (root / "pkg" / "reexport.py").write_text("from pkg.small import helper\n")
    filler = [f"V{i} = {i}" for i in range(2500)]
    big = filler[:2200] + ["def target():", "    a = 1", "    return a"] + filler[2200:]
    (root / "pkg" / "big.py").write_text("\n".join(big) + "\n")
    # A directory the walk must skip, and a test that reaches symbols three ways.
    (root / "web").mkdir()
    (root / "web" / "ignored.py").write_text("def helper():\n    pass\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_a.py").write_text(
        "from pkg.reexport import helper\n"       # a re-export hop to pkg.small
        "from pkg import big\n"                   # a module import ...
        "from pkg.small import nope\n"            # unresolvable
        "def test_x():\n"
        "    big.target(); big.target(); big.V7\n")   # ... read twice: one lookup per name
    return root


def test_the_workload_is_every_first_party_import_in_tests(tmp_path):
    tree = _tree(tmp_path)
    mods = B.source_modules(tree)
    assert "pkg.big" in mods and "web.ignored" not in mods
    tasks, module_imports = B.test_imports(tree, mods)
    assert module_imports == 1
    assert sorted(t[1:] for t in tasks) == [("pkg.big", "V7"), ("pkg.big", "target"),
                                           ("pkg.reexport", "helper"), ("pkg.small", "nope")]


def test_the_scorer_counts_tokens_overhead_and_windows(tmp_path):
    tree = _tree(tmp_path)
    res = B.run(tree, B.Tok())
    s = res["summary"]
    assert s["tokenizer"] == "chars/4 estimate"
    assert s["lookups"] == 3 and s["unresolved"] == 1 and s["reexport_hops"] == 1
    files = {f["file"]: f for f in res["files"]}
    big_lines = (tree / "pkg" / "big.py").read_text().split("\n")
    big = files["pkg/big.py"]
    assert big["lines"] == len(big_lines) and big["windows_2k"] == 2
    assert big["tokens"] == B.Tok().count(B.as_read(big_lines, 1, len(big_lines)))
    assert big["lookups"] == 2 and big["distinct_symbols"] == 2
    # Overhead is the whole file minus the definition, which is 3 lines of it.
    sym = B.Tok().count(B.as_read(big_lines, 2201, 2203))
    assert big["overhead_tokens_total"] == (big["tokens"] - sym) + (
        big["tokens"] - B.Tok().count(B.as_read(big_lines, 8, 8)))
    assert files["pkg/small.py"]["lookups"] == 1          # resolved through the re-export
    assert s["lookups_file_over_2000_lines"] == 2
    assert res["worst_files_by_tokens"][0]["file"] == "pkg/big.py"


def test_grep_then_read_charges_one_grep_and_one_targeted_window(tmp_path):
    tree = _tree(tmp_path)
    res = B.run(tree, B.Tok())
    s = res["summary"]
    # Every definition here fits the first 200-line read: grep + read = 2 calls each.
    assert s["grep_read_calls_mean"] == 2.0 and s["grep_read_multi_window_lookups"] == 0
    # `helper` is also defined in web/, which the walk skips, so no lookup is ambiguous.
    assert s["ambiguous_grep_lookups"] == 0
    assert s["grep_read_tokens_p90"] < files_tokens(res, "pkg/big.py")


def files_tokens(res, name):
    return next(f["tokens"] for f in res["files"] if f["file"] == name)


def test_a_long_definition_pages_forward_in_2000_line_windows(tmp_path):
    lines = ["def long():"] + ["    x = 1"] * 2500 + ["    return x"]
    ft = B.FileTokens(lines, B.Tok())
    sim = B.simulate_lookup("long", "m", 1, len(lines), ft, [("m", 1, len(lines))],
                            {"m": tmp_path / "m.py"}, tmp_path, B.Tok())
    assert sim["calls"] == 1 + 1 + 2                       # grep, 200 lines, 2000, the rest


def test_window_counts_match_retokenizing_the_window():
    """`FileTokens` bisects one encoding's offsets instead of re-encoding each window."""
    class WordTk:                                          # one token per whitespace run
        def encode(self, s, add_special_tokens=False):
            import re
            spans = [m.span() for m in re.finditer(r"\S+|\s+", s)]
            return SimpleNamespace(ids=spans, offsets=spans)
    tok = B.Tok(WordTk(), "word")
    lines = [f"def f{i}(a, b):  return a + b" for i in range(50)]
    ft = B.FileTokens(lines, tok)
    # A token that straddles a window's first line boundary (here the "\n" + padding run)
    # belongs to the previous window: at most one token per window, and 0 over the
    # primary's tokenizer on app/autonomy.py when this was written.
    for lo, hi in ((1, 1), (3, 17), (40, 50), (1, 50)):
        assert abs(ft.window(lo, hi) - tok.count(B.as_read(lines, lo, hi))) <= 1
    assert ft.total == tok.count(B.as_read(lines, 1, 50))


def test_main_writes_a_dated_json(tmp_path):
    tree = _tree(tmp_path / "t")
    out = tmp_path / "out"
    assert B.main(["--tree", str(tree), "--out", str(out), "--label", "fixture"]) == 0
    data = json.loads((out / "navigability-fixture.json").read_text())
    assert data["bench"] == "codebase_navigability" and data["summary"]["lookups"] == 3
