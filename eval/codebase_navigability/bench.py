#!/usr/bin/env python3
"""Codebase navigability bench (#5039): what it costs an agent to find and read a symbol.

Adapted from hermes-agent `evals/codebase_navigability/bench.py` and `lookup_sim.py` (MIT).
Offline and deterministic: no model calls, no network, no writes outside `--out`.

Workload (not hand-picked): every `from <first-party module> import <Name>` in `tests/`,
resolved through re-exports to the module that DEFINES `<Name>`. Each one is a real
"locate and read X" task — the lookups autocode actually makes when it edits Lloyd with
a local model whose context is finite.

Per lookup, in the PRIMARY's own tokenizer (the `tokenizer.json` beside the served model;
a documented chars/4 estimate when it is not on disk, and the JSON says which):

  file_tokens     reading the whole defining file through `Read` (cat -n prefixed,
                  exactly `agent_mcp/builtin_fs.LINE_PREFIX_FMT`)
  symbol_tokens   the definition itself — irreducible, you must read this
  overhead        file_tokens - symbol_tokens: what the file's SIZE costs beyond the answer
  windows_2k      how many `Read` calls at its default 2,000-line window cover the file

And the skilled cost (`lookup_sim`, the hermes `lookup_sim.py` policy): one `Grep` for the
definition, one targeted 200-line `Read` from 5 lines above the hit, then 2,000-line
windows forward while the definition is still running. Charged in calls and tokens.

Lloyd's tests mostly import modules (`from app import backlog_store`) and then read
`backlog_store.Name` — so each distinct `Name` read off a first-party module alias in a
test file is a lookup too (hermes counted from-imports only). An attribute that resolves
to no top-level definition (a module attribute set elsewhere, an instance attribute)
lands in `unresolved`. Tests that import by `sys.path` hacks (the guardian's
`import notify`) are outside the workload, as in hermes.

Usage (from a checkout root; `-m` so `app.paths` resolves the live checkout's tokenizer):
    .venvs/lloyd/bin/python -m eval.codebase_navigability.bench [--tree .] [--out DIR]
writes  <out>/navigability-<YYYY-MM-DD>.json   (default out: eval/measurements/codebase-navigability)
"""
from __future__ import annotations

import argparse
import ast
import bisect
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

#: Top-level directories that hold no first-party importable Python, or are not Lloyd's.
SKIP_TOP = {".git", ".venvs", ".venv", "venv", "node_modules", "web", "qmd", "__pycache__",
            "tests", "chrome-extension", "agent-services", "architecture", ".claude",
            "dist", "build"}
READ_WINDOW = 2000          # agent_mcp/builtin_fs.DEFAULT_READ_LINES
FIRST_READ = 200            # the careful agent's first targeted read (hermes lookup_sim)
MARGIN = 5                  # lines of context above the grep hit
LINE_PREFIX_FMT = "%6d\t%s"  # agent_mcp/builtin_fs.LINE_PREFIX_FMT
#: The primary's tokenizer, relative to a checkout (the model dir is gitignored, so a
#: worktree falls back to the live checkout's copy).
PRIMARY_TOKENIZER_REL = "agent-services/llm/models/Inferact-Qwen3.8-Flash-Next-NVFP4/tokenizer.json"
DEFAULT_OUT_REL = "eval/measurements/codebase-navigability"


# ── tokenizer ─────────────────────────────────────────────────────────────
class Tok:
    """A token counter that can also answer "how many tokens of this text fall inside
    this character range", so a file is tokenized ONCE and every read window over it is
    a bisect (the first cut re-tokenized each window and took ~5 min over this tree).
    `tk=None` is the chars/4 estimate."""

    def __init__(self, tk=None, label: str = "chars/4 estimate"):
        self.tk, self.label = tk, label

    def count(self, s: str) -> int:
        if self.tk is None:
            return (len(s) + 3) // 4
        return len(self.tk.encode(s, add_special_tokens=False).ids)

    def starts(self, s: str) -> list[int] | None:
        if self.tk is None:
            return None
        return [o[0] for o in self.tk.encode(s, add_special_tokens=False).offsets]


class FileTokens:
    """One file as `Read` returns it, tokenized once; `window(lo, hi)` is the token count
    of 1-indexed lines lo..hi as one `Read` call would return them (±1 at the edges)."""

    def __init__(self, lines: list[str], tok: Tok):
        rendered = [LINE_PREFIX_FMT % (i, line) for i, line in enumerate(lines, start=1)]
        self.line_start: list[int] = []
        pos = 0
        for r in rendered:
            self.line_start.append(pos)
            pos += len(r) + 1                       # the joining "\n"
        self.text = "\n".join(rendered)
        self.tok = tok
        self._starts = tok.starts(self.text)
        self.total = len(self._starts) if self._starts is not None else tok.count(self.text)

    def window(self, lo: int, hi: int) -> int:
        a = self.line_start[lo - 1]
        b = self.line_start[hi] - 1 if hi < len(self.line_start) else len(self.text)
        if self._starts is None:
            return self.tok.count(self.text[a:b])
        return bisect.bisect_left(self._starts, b) - bisect.bisect_left(self._starts, a)


def load_tokenizer(tree: Path, explicit: str | None = None) -> Tok:
    """The primary's tokenizer.json via `tokenizers`; else the chars/4 estimate."""
    candidates = [Path(explicit)] if explicit else []
    candidates.append(tree / PRIMARY_TOKENIZER_REL)
    try:
        from app.paths import LIVE_CHECKOUT
        candidates.append(LIVE_CHECKOUT / PRIMARY_TOKENIZER_REL)
    except Exception:
        pass
    try:
        from tokenizers import Tokenizer
    except Exception:
        Tokenizer = None
    if Tokenizer is not None:
        for c in candidates:
            if c.is_file():
                return Tok(Tokenizer.from_file(str(c)), f"{c.parent.name}/tokenizer.json")
    if explicit:
        raise SystemExit(f"--tokenizer {explicit}: not loadable")
    sys.stderr.write("primary tokenizer not found; falling back to chars/4 (the JSON says so)\n")
    return Tok()


def as_read(lines: list[str], start: int, end: int) -> str:
    """What `Read` returns for 1-indexed lines start..end inclusive."""
    return "\n".join(LINE_PREFIX_FMT % (i, lines[i - 1]) for i in range(start, end + 1))


# ── the tree ──────────────────────────────────────────────────────────────
def source_modules(tree: Path) -> dict[str, Path]:
    mods: dict[str, Path] = {}
    for dp, dns, fns in os.walk(tree):
        rel = os.path.relpath(dp, tree)
        top = rel.split(os.sep)[0]
        if rel != "." and (top in SKIP_TOP or top.startswith(".")):
            dns[:] = []
            continue
        dns[:] = [d for d in dns if d != "__pycache__" and "-" not in d]
        for f in fns:
            if f.endswith(".py"):
                p = Path(dp) / f
                m = os.path.relpath(p, tree)[:-3].replace(os.sep, ".").removesuffix(".__init__")
                if "-" not in m:
                    mods[m] = p
    return mods


def top_level_defs(src: str) -> dict[str, tuple[int, int, ast.AST]]:
    out: dict[str, tuple[int, int, ast.AST]] = {}
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return out
    for n in tree.body:
        names: list[str] = []
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [n.name]
        elif isinstance(n, ast.Assign):
            names = [t.id for t in n.targets if isinstance(t, ast.Name)]
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            names = [n.target.id]
        start = n.lineno
        if getattr(n, "decorator_list", None):
            start = min(d.lineno for d in n.decorator_list)
        for nm in names:
            out[nm] = (start, n.end_lineno, n)
    return out


def _reexports(src: str) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    try:
        t = ast.parse(src)
    except SyntaxError:
        return out
    for n in t.body:
        if isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            for a in n.names:
                out[a.asname or a.name] = (n.module, a.name)
    return out


def _is_alias(node) -> bool:
    return isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(getattr(node, "value", None), ast.Name)


def test_imports(tree: Path, mods: dict[str, Path]) -> tuple[list[tuple[str, str, str]], int]:
    """(test_file, module, name) lookups under tests/, plus the count of module imports.

    Two shapes reach a first-party symbol, and Lloyd's tests use the second more than the
    first: `from app.x import Name` (one lookup, as in hermes), and a module import —
    `from app import x` / `import app.x as x` — followed by `x.Name` in the test body,
    which is one lookup per distinct `Name` per test file. A module whose attributes are
    never read off it is counted in `module_imports` and not scored.
    """
    tasks: list[tuple[str, str, str]] = []
    module_imports = 0
    for dp, dns, fns in os.walk(tree / "tests"):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for f in sorted(fns):
            if not f.endswith(".py"):
                continue
            p = Path(dp) / f
            try:
                t = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError:
                continue
            rel = os.path.relpath(p, tree)
            aliases: dict[str, str] = {}          # local name -> first-party module
            for n in ast.walk(t):
                if isinstance(n, ast.ImportFrom) and n.module and n.level == 0 and n.module in mods:
                    for a in n.names:
                        if a.name == "*":
                            continue
                        sub = f"{n.module}.{a.name}"
                        if sub in mods:
                            module_imports += 1
                            aliases[a.asname or a.name] = sub
                        else:
                            tasks.append((rel, n.module, a.name))
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        if a.name in mods and a.asname:
                            module_imports += 1
                            aliases[a.asname] = a.name
            seen: set[tuple[str, str]] = set()
            for n in ast.walk(t):
                if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                        and n.value.id in aliases):
                    key = (aliases[n.value.id], n.attr)
                    if key not in seen and f"{key[0]}.{key[1]}" not in mods:
                        seen.add(key)
                        tasks.append((rel, key[0], key[1]))
    return tasks, module_imports


def resolve_definer(mods, name, start_mod, cache, depth=0):
    """Follow re-exports to the module whose top level DEFINES `name`."""
    if depth > 6 or start_mod not in mods:
        return None
    if start_mod not in cache:
        src = mods[start_mod].read_text(encoding="utf-8", errors="replace")
        cache[start_mod] = (src, top_level_defs(src), _reexports(src))
    src, defs, rex = cache[start_mod]
    if name in defs and not _is_alias(defs[name][2]):
        return start_mod
    if name in rex:
        return resolve_definer(mods, rex[name][1], rex[name][0], cache, depth + 1)
    return start_mod if name in defs else None


# ── the skilled lookup (hermes lookup_sim policy) ─────────────────────────
def def_index(mods: dict[str, Path], cache_lines: dict[str, list[str]]):
    """name -> [(relpath, start, end)] for every def/class anywhere in first-party code:
    what `Grep "def X\\b|class X\\b"` would return."""
    idx: dict[str, list[tuple[str, int, int]]] = {}
    for m, p in sorted(mods.items()):
        src = p.read_text(encoding="utf-8", errors="replace")
        cache_lines[m] = src.split("\n")
        try:
            t = ast.parse(src)
        except SyntaxError:
            continue
        for n in ast.walk(t):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                s = min([d.lineno for d in n.decorator_list] + [n.lineno])
                idx.setdefault(n.name, []).append((m, s, n.end_lineno))
    return idx


def simulate_lookup(name: str, definer: str, start: int, end: int, ft: FileTokens,
                    hits: list[tuple[str, int, int]], mods: dict[str, Path], tree: Path,
                    tok: Tok):
    """Grep once (every def/class hit, one line each), Read 200 lines from 5 above the
    right hit, then page 2,000-line windows while the definition continues."""
    grep_out = "\n".join(
        f"{os.path.relpath(mods[m], tree)}:{s}:def {name}(...)" for m, s, _ in hits) \
        or f"{os.path.relpath(mods[definer], tree)}:{start}:{name} = ..."
    tokens = tok.count(grep_out)
    calls = 1
    n = len(ft.line_start)
    lo = max(1, start - MARGIN)
    hi = min(n, lo + FIRST_READ - 1)
    tokens += ft.window(lo, hi)
    calls += 1
    while hi < end:
        lo = hi + 1
        hi = min(n, lo + READ_WINDOW - 1)
        tokens += ft.window(lo, hi)
        calls += 1
    return {"calls": calls, "tokens": tokens, "grep_hits": max(1, len(hits))}


# ── aggregation ───────────────────────────────────────────────────────────
def _q(a: list, p: float):
    return sorted(a)[min(len(a) - 1, int(len(a) * p))] if a else 0


def run(tree: Path, tok: Tok, worst_n: int = 10) -> dict:
    t0 = time.monotonic()
    mods = source_modules(tree)
    tasks, module_imports = test_imports(tree, mods)
    cache: dict = {}
    lines_of: dict[str, list[str]] = {}
    idx = def_index(mods, lines_of)
    file_tok: dict[str, FileTokens] = {}
    sym_cache: dict[tuple[str, str], dict] = {}
    rows: list[dict] = []
    unresolved = 0
    for test_file, mod, name in tasks:
        definer = resolve_definer(mods, name, mod, cache)
        if definer is None or name not in cache[definer][1]:
            unresolved += 1
            continue
        key = (definer, name)
        if key not in sym_cache:
            s, e, _node = cache[definer][1][name]
            lines = lines_of[definer]
            if definer not in file_tok:
                file_tok[definer] = FileTokens(lines, tok)
            ft_ = file_tok[definer]
            sim = simulate_lookup(name, definer, s, e, ft_, idx.get(name, []), mods, tree, tok)
            sym_cache[key] = {
                "file_lines": len(lines), "file_tokens": ft_.total,
                "symbol_lines": e - s + 1, "symbol_tokens": ft_.window(s, e),
                "siblings": len(cache[definer][1]) - 1,
                "windows_2k": -(-len(lines) // READ_WINDOW),
                "sim_calls": sim["calls"], "sim_tokens": sim["tokens"], "grep_hits": sim["grep_hits"],
            }
        r = sym_cache[key]
        rows.append({"test": test_file, "imported_from": mod, "name": name, "definer": definer,
                     "reexported": definer != mod, **r,
                     "overhead_tokens": r["file_tokens"] - r["symbol_tokens"]})
    if not rows:
        raise SystemExit("no resolvable first-party symbol imports under tests/")

    ft = [r["file_tokens"] for r in rows]
    ov = [r["overhead_tokens"] for r in rows]
    st = [r["symbol_tokens"] for r in rows]
    wn = [r["windows_2k"] for r in rows]
    sc = [r["sim_calls"] for r in rows]
    stok = [r["sim_tokens"] for r in rows]

    per_file: dict[str, dict] = {}
    for r in rows:
        f = per_file.setdefault(r["definer"], {
            "file": os.path.relpath(mods[r["definer"]], tree), "lines": r["file_lines"],
            "tokens": r["file_tokens"], "windows_2k": r["windows_2k"], "lookups": 0,
            "symbols": set(), "overhead_total": 0, "symbol_tokens": []})
        f["lookups"] += 1
        f["symbols"].add(r["name"])
        f["overhead_total"] += r["overhead_tokens"]
        f["symbol_tokens"].append(r["symbol_tokens"])
    files = []
    for f in per_file.values():
        files.append({"file": f["file"], "lines": f["lines"], "tokens": f["tokens"],
                      "windows_2k": f["windows_2k"], "lookups": f["lookups"],
                      "distinct_symbols": len(f["symbols"]),
                      "symbol_tokens_p50": int(statistics.median(f["symbol_tokens"])),
                      "overhead_tokens_total": f["overhead_total"]})
    files.sort(key=lambda x: (-x["tokens"], x["file"]))

    summary = {
        "tokenizer": tok.label,
        "lookups": len(rows), "unresolved": unresolved, "module_imports": module_imports,
        "distinct_symbols": len(sym_cache), "distinct_defining_files": len(per_file),
        "file_tokens_p50": _q(ft, .5), "file_tokens_p90": _q(ft, .9), "file_tokens_p99": _q(ft, .99),
        "file_tokens_mean": round(statistics.mean(ft)), "file_tokens_max": max(ft),
        "symbol_tokens_p50": _q(st, .5), "symbol_tokens_p90": _q(st, .9),
        "overhead_tokens_p50": _q(ov, .5), "overhead_tokens_p90": _q(ov, .9),
        "overhead_tokens_mean": round(statistics.mean(ov)),
        "overhead_ratio_p50": _q([r["file_tokens"] / max(1, r["symbol_tokens"]) for r in rows], .5),
        "windows_2k_mean": round(statistics.mean(wn), 2), "windows_2k_p90": _q(wn, .9),
        "lookups_file_over_2000_lines": sum(1 for r in rows if r["file_lines"] > READ_WINDOW),
        "lookups_file_over_32k_tokens": sum(1 for x in ft if x > 32_000),
        "lookups_file_over_128k_tokens": sum(1 for x in ft if x > 128_000),
        "reexport_hops": sum(1 for r in rows if r["reexported"]),
        "grep_read_calls_mean": round(statistics.mean(sc), 2),
        "grep_read_tokens_p50": _q(stok, .5), "grep_read_tokens_p90": _q(stok, .9),
        "grep_read_tokens_mean": round(statistics.mean(stok)),
        "grep_read_multi_window_lookups": sum(1 for x in sc if x > 2),
        "ambiguous_grep_lookups": sum(1 for r in rows if r["grep_hits"] > 1),
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    return {
        "summary": summary,
        "policy": {"read_window": READ_WINDOW, "first_read": FIRST_READ, "margin": MARGIN,
                   "line_prefix": LINE_PREFIX_FMT, "skip_top": sorted(SKIP_TOP)},
        "worst_files_by_tokens": files[:worst_n],
        "worst_files_by_overhead_paid": sorted(
            files, key=lambda x: (-x["overhead_tokens_total"], x["file"]))[:worst_n],
        "files": files,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tree", default=".")
    ap.add_argument("--out", default=None, help=f"default: <tree>/{DEFAULT_OUT_REL}")
    ap.add_argument("--tokenizer", default=None, help="a tokenizer.json (default: the primary's)")
    ap.add_argument("--label", default=None, help="output stem suffix (default: the date)")
    a = ap.parse_args(argv)
    tree = Path(a.tree).resolve()
    tok = load_tokenizer(tree, a.tokenizer)
    res = run(tree, tok)
    try:
        head = subprocess.run(["git", "-C", str(tree), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        head = ""
    res = {"bench": "codebase_navigability", "date": date.today().isoformat(),
           "tree": str(tree), "commit": head, **res}
    out = Path(a.out) if a.out else tree / DEFAULT_OUT_REL
    out.mkdir(parents=True, exist_ok=True)
    stem = f"navigability-{a.label or res['date']}"
    path = out / f"{stem}.json"
    path.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(res["summary"], indent=1))
    print("worst files by tokens:")
    for f in res["worst_files_by_tokens"]:
        print(f"  {f['tokens']:>8} tok {f['lines']:>6} lines {f['windows_2k']} win "
              f"{f['lookups']:>4} lookups  {f['file']}")
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
