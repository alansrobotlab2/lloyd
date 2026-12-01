"""Code graph module — resolution, traversal, staleness, refresh, hygiene.

Everything runs against a synthetic graph.json in tmp_path rather than the
real 10 MB build: the shape is what is being pinned, and a test that needs a
15-second graphify run is a test nobody runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from agent_mcp import annotations as A, code_graph as CG, main as M


# ── fixtures ────────────────────────────────────────────────────────────────

def _node(nid, label, src, loc="L1", **kw):
    d = {"id": nid, "label": label, "source_file": src, "source_location": loc,
         "file_type": "code", "_origin": "ast"}
    d.update(kw)
    return d


def _link(u, v, relation, src, loc):
    return {"source": u, "target": v, "relation": relation, "_origin": "ast",
            "confidence": "EXTRACTED", "source_file": src, "source_location": loc}


def _graph_doc(commit="c0ffee", edges_key="links"):
    """a() -> b(); Gate.run() called by uses_gate(); duplicate main()."""
    nodes = [
        _node("mod_a", "a.py", "pkg/a.py"),
        _node("mod_b", "b.py", "pkg/b.py"),
        _node("a_fn", "a()", "pkg/a.py", "L10", _callable=True),
        _node("b_fn", "b()", "pkg/b.py", "L20", _callable=True),
        _node("gate", "Gate", "pkg/b.py", "L40", _callable=True, _callable_class=True),
        _node("gate_run", ".run()", "pkg/b.py", "L45", _callable=True),
        _node("uses_gate", "uses_gate()", "pkg/a.py", "L60", _callable=True),
        _node("main_a", "main()", "pkg/a.py", "L90", _callable=True),
        _node("main_b", "main()", "pkg/b.py", "L91", _callable=True),
        _node("why_a", "why a exists", "pkg/a.py", "L10", file_type="rationale"),
    ]
    links = [
        _link("mod_a", "a_fn", "contains", "pkg/a.py", "L10"),
        _link("mod_a", "uses_gate", "contains", "pkg/a.py", "L60"),
        _link("mod_a", "main_a", "contains", "pkg/a.py", "L90"),
        _link("mod_b", "b_fn", "contains", "pkg/b.py", "L20"),
        _link("mod_b", "gate", "contains", "pkg/b.py", "L40"),
        _link("mod_b", "main_b", "contains", "pkg/b.py", "L91"),
        _link("gate", "gate_run", "method", "pkg/b.py", "L45"),
        _link("a_fn", "b_fn", "calls", "pkg/a.py", "L12"),
        _link("uses_gate", "gate_run", "calls", "pkg/a.py", "L62"),
        _link("main_a", "a_fn", "calls", "pkg/a.py", "L92"),
        _link("why_a", "a_fn", "rationale_for", "pkg/a.py", "L10"),
    ]
    return {"directed": False, "multigraph": False, "graph": {},
            "nodes": nodes, edges_key: links, "built_at_commit": commit}


@pytest.fixture(autouse=True)
def _clean_module_state(tmp_path, monkeypatch):
    # Every test gets its own graph store: graphs live under the data root now,
    # keyed by tree, and one test's graph must not answer for another's tree.
    monkeypatch.setattr(CG, "CODE_GRAPH_DIR", tmp_path / "code-graph-store")
    CG._CACHE.clear()
    CG._LOCKS.clear()
    CG._LAST_REFRESH.clear()
    CG._WORKTREES["at"] = 0.0
    CG._WORKTREES["paths"] = []
    CG._VERSION_CACHE.clear()
    yield
    CG._CACHE.clear()


def _write_graph(root: Path, doc: dict) -> Path:
    gp = CG.graph_path_for(root)
    gp.parent.mkdir(parents=True, exist_ok=True)
    gp.write_text(json.dumps(doc))
    return gp


def _git(root: Path, *args: str):
    return subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True, check=False)


@pytest.fixture
def repo(tmp_path):
    """A real git repo with a graph built at HEAD."""
    root = tmp_path / "tree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("def a():\n    pass\n")
    (root / "pkg" / "b.py").write_text("def b():\n    pass\n")
    _git(root.parent, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    _write_graph(root, _graph_doc(commit=head))
    return root


@pytest.fixture
def plain(tmp_path):
    """A non-git directory with a graph."""
    root = tmp_path / "plain"
    root.mkdir()
    _write_graph(root, _graph_doc())
    return root


# ── registration and contract ───────────────────────────────────────────────

def test_module_is_registered_and_meets_the_contract():
    assert CG in M.MODULES
    M._check_module(CG)


async def test_six_graph_tools_are_advertised():
    names = [t.name for t in await CG.list_tools()]
    assert names == ["graph_explain", "graph_affected", "graph_path",
                     "graph_hubs", "graph_status", "graph_refresh"]


async def test_query_tools_are_read_only_and_refresh_is_only_idempotent():
    for n in ("graph_explain", "graph_affected", "graph_path", "graph_hubs",
              "graph_status"):
        assert n in A.READ_ONLY, f"{n} must be usable in plan mode"
    assert "graph_refresh" not in A.READ_ONLY
    assert "graph_refresh" in A.IDEMPOTENT
    assert not (A.DESTRUCTIVE & {"graph_refresh"})


async def test_no_tool_declares_its_own_caption_field():
    """The harness injects `summary`; a second caption field splits the answer."""
    for t in await CG.list_tools():
        props = set((t.input_schema or {}).get("properties", {}))
        assert "summary" not in props, t.name
        assert "description" not in props, t.name


async def test_unknown_tool_name_is_an_error_not_a_crash():
    res = await CG.call_tool("graph_nope", {})
    assert res.is_error
    assert "Unknown tool" in res.content[0].text


# ── loading ─────────────────────────────────────────────────────────────────

async def test_loader_accepts_the_raw_edges_shape(tmp_path):
    """A half-finished `graphify update --no-cluster` writes `edges`."""
    root = tmp_path / "raw"
    root.mkdir()
    _write_graph(root, _graph_doc(edges_key="edges"))
    entry = await CG.load_graph(root)
    assert entry is not None
    assert entry.n_edges == 11


async def test_missing_graph_loads_as_none(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert await CG.load_graph(root) is None


async def test_cache_is_keyed_on_mtime_and_size(plain):
    first = await CG.load_graph(plain)
    again = await CG.load_graph(plain)
    assert again is first, "unchanged graph.json must not be re-parsed"

    doc = _graph_doc()
    doc["nodes"].append(_node("extra", "extra()", "pkg/c.py", "L1", _callable=True))
    gp = _write_graph(plain, doc)
    os.utime(gp, (time.time() + 5, time.time() + 5))
    third = await CG.load_graph(plain)
    assert third is not first
    assert third.n_nodes == first.n_nodes + 1


async def test_cache_is_bounded_by_max_cached_roots(tmp_path, monkeypatch):
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "code_graph", {"max_cached_roots": 2})
    roots = []
    for i in range(3):
        r = tmp_path / f"r{i}"
        r.mkdir()
        _write_graph(r, _graph_doc())
        roots.append(r)
        await CG.load_graph(r)
    assert len(CG._CACHE) == 2
    assert str(roots[0]) not in CG._CACHE


# ── root resolution ─────────────────────────────────────────────────────────

def test_root_defaults_to_lloyd_home():
    from app.paths import LLOYD_HOME
    assert CG.resolve_root("") == Path(os.path.realpath(LLOYD_HOME))
    assert CG.resolve_root(None) == Path(os.path.realpath(LLOYD_HOME))


def test_root_rejects_a_relative_path():
    with pytest.raises(CG.RootError):
        CG.resolve_root("app/harness")


def test_root_rejects_a_nonexistent_absolute_path(tmp_path):
    with pytest.raises(CG.RootError):
        CG.resolve_root(str(tmp_path / "nope"))


def test_root_accepts_a_round_id(monkeypatch, tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    import scripts.automod.worktree as W
    monkeypatch.setattr(W, "worktree_path", lambda rid: wt)
    assert CG.resolve_root("SM_20260908_101010") == Path(os.path.realpath(wt))


def test_round_id_without_a_worktree_is_an_error(monkeypatch, tmp_path):
    import scripts.automod.worktree as W
    monkeypatch.setattr(W, "worktree_path", lambda rid: tmp_path / "gone")
    with pytest.raises(CG.RootError):
        CG.resolve_root("SM_20260908_101010")


# ── symbol resolution ───────────────────────────────────────────────────────

async def test_bare_name_resolves_through_the_parenthesised_label(plain):
    entry = await CG.load_graph(plain)
    assert CG.resolve_symbol(entry, "a").node == "a_fn"
    assert CG.resolve_symbol(entry, "a()").node == "a_fn"


async def test_class_dot_method_resolves_through_containment(plain):
    entry = await CG.load_graph(plain)
    assert CG.resolve_symbol(entry, "Gate.run").node == "gate_run"


async def test_file_argument_disambiguates(plain):
    entry = await CG.load_graph(plain)
    res = CG.resolve_symbol(entry, "main")
    assert res.node is None and sorted(res.candidates) == ["main_a", "main_b"]
    assert CG.resolve_symbol(entry, "main", "pkg/b.py").node == "main_b"


async def test_a_file_hint_is_a_filter_not_a_preference(plain):
    """#725: `main` is defined in pkg/a.py and pkg/b.py. Scoped to a file that
    holds neither, the old resolver fell back to every candidate and could
    answer about a stranger's symbol; now it resolves to nothing and says
    which hint missed and where the symbol does live."""
    entry = await CG.load_graph(plain)
    res = CG.resolve_symbol(entry, "main", "pkg/c.py")
    assert res.node is None and res.candidates == []
    assert res.unmatched_hint == "pkg/c.py"
    assert sorted(res.nearest) == ["main_a", "main_b"]
    # A symbol unique to one file, hinted at the other, is the same miss.
    res = CG.resolve_symbol(entry, "a", "pkg/b.py")
    assert res.node is None and res.unmatched_hint == "pkg/b.py"
    # The hint still matches on a path boundary, and still disambiguates.
    assert CG.resolve_symbol(entry, "main", "b.py").node == "main_b"
    assert CG.resolve_symbol(entry, "main", "/abs/tree/pkg/a.py").node == "main_a"
    assert CG.resolve_symbol(entry, "main", "otherpkg/b.py").unmatched_hint


async def test_tools_say_the_symbol_is_not_in_the_hinted_file(plain):
    for tool in ("graph_explain", "graph_affected"):
        res = await CG.call_tool(tool, {"symbol": "main", "file": "pkg/c.py",
                                        "root": str(plain)})
        assert res.is_error, tool
        payload = json.loads(res.content[0].text)
        assert payload["error"] == "no symbol named 'main' in pkg/c.py"
        assert any("pkg/a.py" in d for d in payload["defined_elsewhere"])


async def test_a_path_resolves_to_the_file_node(plain):
    entry = await CG.load_graph(plain)
    assert CG.resolve_symbol(entry, "pkg/a.py").node == "mod_a"


async def test_rationale_nodes_are_never_a_resolution(plain):
    entry = await CG.load_graph(plain)
    res = CG.resolve_symbol(entry, "why a exists")
    assert res.node is None and res.candidates == []


async def test_no_match_returns_nearest(plain):
    entry = await CG.load_graph(plain)
    res = CG.resolve_symbol(entry, "uses_gat")
    assert res.node is None
    assert any("uses_gate" in n for n in res.nearest)


# ── explain ─────────────────────────────────────────────────────────────────

async def test_explain_uses_the_edge_call_site_not_the_node(plain):
    out = (await CG.call_tool("graph_explain",
                              {"symbol": "b", "root": str(plain)})).content[0].text
    assert "<-- a() [calls] pkg/a.py:L12" in out


async def test_explain_hides_rationale_and_containment_from_the_lists(plain):
    out = (await CG.call_tool("graph_explain",
                              {"symbol": "a", "root": str(plain)})).content[0].text
    assert "rationale_for" not in out
    assert "[contains]" not in out
    assert "contained by: a.py" in out


async def test_explain_reports_members(plain):
    out = (await CG.call_tool("graph_explain",
                              {"symbol": "Gate", "root": str(plain)})).content[0].text
    assert "members (1): .run()" in out


async def test_ambiguous_symbol_is_a_listing_not_an_error(plain):
    res = await CG.call_tool("graph_explain", {"symbol": "main", "root": str(plain)})
    assert res.is_error is False
    text = res.content[0].text
    assert "matches 2 nodes" in text and "id: main_a" in text and "id: main_b" in text


async def test_unknown_symbol_errors_with_nearest(plain):
    res = await CG.call_tool("graph_explain", {"symbol": "uses_gat", "root": str(plain)})
    assert res.is_error
    payload = json.loads(res.content[0].text)
    assert "no node matching" in payload["error"]
    assert payload["nearest"]


async def test_output_is_bounded_by_limit(plain):
    out = (await CG.call_tool("graph_explain",
                              {"symbol": "a", "root": str(plain), "limit": 3})
           ).content[0].text
    assert "more line(s) omitted" in out


# ── affected ────────────────────────────────────────────────────────────────

async def test_affected_groups_by_depth(plain):
    out = (await CG.call_tool("graph_affected",
                              {"symbol": "b", "root": str(plain), "depth": 2})
           ).content[0].text
    assert "depth 1 (1):" in out and "a()" in out
    assert "depth 2 (1):" in out and "main()" in out


async def test_affected_seeds_with_members_so_a_class_reaches_method_callers(plain):
    out = (await CG.call_tool("graph_affected",
                              {"symbol": "Gate", "root": str(plain)})).content[0].text
    assert "member(s) of the symbol" in out
    assert "uses_gate()" in out


async def test_affected_summarises_files(plain):
    out = (await CG.call_tool("graph_affected",
                              {"symbol": "b", "root": str(plain), "depth": 2})
           ).content[0].text
    assert "files (1): pkg/a.py x2" in out


async def test_affected_depth_is_clamped(plain):
    out = (await CG.call_tool("graph_affected",
                              {"symbol": "b", "root": str(plain), "depth": 99})
           ).content[0].text
    assert "depth 4," in out


# ── path ────────────────────────────────────────────────────────────────────

async def test_path_excludes_containment(plain):
    """Without this every symbol is two hops from every other via its file."""
    out = (await CG.call_tool("graph_path",
                              {"a": "a", "b": "Gate.run", "root": str(plain)})
           ).content[0].text
    assert "no path" in out


async def test_path_reports_hops_with_relations(plain):
    out = (await CG.call_tool("graph_path",
                              {"a": "main", "a_file": "pkg/a.py", "b": "b",
                               "root": str(plain)})).content[0].text
    assert "2 hop(s):" in out and "[calls]" in out


async def test_path_supports_undirected(plain):
    res = await CG.call_tool("graph_path",
                             {"a": "b", "b": "main", "b_file": "pkg/a.py",
                              "root": str(plain), "undirected": True})
    assert res.is_error is False
    assert "2 hop(s):" in res.content[0].text


async def test_no_path_is_not_an_error(plain):
    res = await CG.call_tool("graph_path",
                             {"a": "a", "b": "Gate.run", "root": str(plain)})
    assert res.is_error is False


# ── hubs ────────────────────────────────────────────────────────────────────

async def test_hubs_excludes_file_and_rationale_nodes(plain):
    body = (await CG.call_tool("graph_hubs", {"root": str(plain), "top": 20})
            ).content[0].text.split("connected code nodes")[1]
    rows = [ln.strip() for ln in body.splitlines() if ln.strip()]
    assert not [r for r in rows if r.startswith("a.py ") or r.startswith("b.py ")], rows
    assert "why a exists" not in body
    assert any(r.startswith("a() ") for r in rows), rows


async def test_hubs_prefix_scopes_the_ranking(plain):
    out = (await CG.call_tool("graph_hubs",
                              {"root": str(plain), "prefix": "pkg/b.py"})
           ).content[0].text
    assert "uses_gate()" not in out
    assert "b()" in out


# ── staleness ───────────────────────────────────────────────────────────────

async def test_fresh_repo_is_not_stale(repo):
    entry = await CG.load_graph(repo)
    st = await CG.staleness(repo, entry)
    assert st.stale is False, st.reasons


async def test_commit_mismatch_is_stale(repo):
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    entry = await CG.load_graph(repo)
    st = await CG.staleness(repo, entry)
    assert st.stale and "HEAD moved" in st.reasons[0]
    assert st.dirty_only is False


async def test_newer_uncommitted_python_is_stale_but_a_txt_is_not(repo):
    entry = await CG.load_graph(repo)
    (repo / "pkg" / "c.txt").write_text("scratch")
    st = await CG.staleness(repo, entry)
    assert st.stale is False, st.reasons

    (repo / "pkg" / "c.py").write_text("def c():\n    pass\n")
    st = await CG.staleness(repo, entry)
    assert st.stale and st.dirty_only
    assert "uncommitted edits" in st.reasons[0]


async def test_non_git_root_is_never_stale_once_built(plain):
    entry = await CG.load_graph(plain)
    st = await CG.staleness(plain, entry)
    assert st.is_git is False and st.stale is False


async def test_non_git_root_never_auto_refreshes(plain, monkeypatch):
    calls = []
    async def _never(*a, **kw):
        calls.append(a)
        return {"error": "should not run"}
    monkeypatch.setattr(CG, "refresh", _never)
    entry, st, notes = await CG.ensure_graph(plain)
    assert entry is not None and calls == []


async def test_header_says_a_non_git_root_has_unknown_staleness(plain):
    out = (await CG.call_tool("graph_status", {"root": str(plain)})).content[0].text
    assert json.loads(out)["is_git_repo"] is False


# ── refresh ─────────────────────────────────────────────────────────────────

class _FakeProc:
    def __init__(self, rc=0, out=b"", err=b"", hang=False):
        self.returncode = rc
        self._out, self._err, self._hang = out, err, hang
        self.pid = os.getpid()

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(3600)
        return self._out, self._err

    async def wait(self):
        return self.returncode


def _record_exec(monkeypatch, doc_after=None, root=None, rc=0, hang=False):
    seen = []

    real_exec = asyncio.create_subprocess_exec

    async def fake(*argv, cwd=None, env=None, stdout=None, stderr=None,
                   start_new_session=False):
        seen.append({"argv": list(argv), "cwd": cwd, "env": env,
                     "start_new_session": start_new_session})
        if argv[0] == "git":
            return await real_exec(
                *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        if doc_after is not None and root is not None and argv[1] == "update":
            _write_graph(root, doc_after)
        return _FakeProc(rc=rc, hang=hang)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    return seen


async def test_refresh_runs_update_then_cluster_only_in_its_own_session(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    seen = _record_exec(monkeypatch, doc_after=_graph_doc(commit=head), root=repo)
    result = await CG.refresh(repo, force=True)
    assert "error" not in result, result
    steps = [s["argv"] for s in seen if s["argv"][0] != "git"]
    assert steps[0][1:] == ["update", str(repo), "--no-cluster"]
    assert steps[1][1:] == ["cluster-only", str(repo), "--no-label", "--no-viz"]
    assert all(s["start_new_session"] for s in seen if s["argv"][0] != "git")
    assert {s["env"]["GRAPHIFY_OUT"] for s in seen if s["argv"][0] != "git"} \
        == {str(CG.graph_dir_for(repo))}


async def test_refresh_timeout_kills_the_process_group(repo, monkeypatch):
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "code_graph", {"refresh_timeout_s": 0.05})
    _record_exec(monkeypatch, hang=True)
    killed = []
    import agent_mcp.builtin_bash as BB
    monkeypatch.setattr(BB, "_kill_proc_tree", lambda p: killed.append(p))
    result = await CG.refresh(repo, force=True)
    assert "timed out" in result["error"]
    assert killed


async def test_missing_binary_is_reported_not_raised(repo, monkeypatch):
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": "/nonexistent/graphify"})
    result = await CG.refresh(repo, force=True)
    assert "not found" in result["error"]


async def test_missing_binary_still_answers_from_an_existing_graph(repo, monkeypatch):
    from app.config import CONFIG
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": "/nonexistent/graphify"})
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    res = await CG.call_tool("graph_explain", {"symbol": "a", "root": str(repo)})
    assert res.is_error is False
    assert "cannot refresh" in res.content[0].text
    assert "<-- main() [calls]" in res.content[0].text


async def test_concurrent_callers_build_once(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    seen = _record_exec(monkeypatch, doc_after=_graph_doc(commit=head), root=repo)
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    await asyncio.gather(*[CG.refresh(repo) for _ in range(3)])
    updates = [s for s in seen if s["argv"][0] != "git" and s["argv"][1] == "update"]
    assert len(updates) == 1, f"built {len(updates)} times"


async def test_refresh_false_answers_stale_and_says_so(repo):
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    out = (await CG.call_tool("graph_explain",
                              {"symbol": "a", "root": str(repo), "refresh": False})
           ).content[0].text
    assert "STALE" in out and "refresh=false" in out


async def test_dirty_rule_is_debounced(repo, monkeypatch):
    await CG.load_graph(repo)
    (repo / "pkg" / "c.py").write_text("def c():\n    pass\n")
    CG._LAST_REFRESH[str(repo)] = time.time()
    calls = []
    async def _never(*a, **kw):
        calls.append(a)
        return {}
    monkeypatch.setattr(CG, "refresh", _never)
    _entry, _st, notes = await CG.ensure_graph(repo)
    assert calls == []
    assert any("debounced" in n for n in notes), notes


async def test_status_never_builds(repo, monkeypatch):
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    calls = []
    async def _never(*a, **kw):
        calls.append(a)
        return {}
    monkeypatch.setattr(CG, "refresh", _never)
    out = json.loads((await CG.call_tool("graph_status", {"root": str(repo)})
                      ).content[0].text)
    assert calls == []
    assert out["stale"] is True and out["exists"] is True


async def test_status_on_a_root_with_no_graph(tmp_path):
    root = tmp_path / "bare"
    root.mkdir()
    out = json.loads((await CG.call_tool("graph_status", {"root": str(root)})
                      ).content[0].text)
    assert out["exists"] is False and out["nodes"] == 0


# ── cold-build cache seeding (#4756) ────────────────────────────────────────
#
# A fresh automod worktree has no graph of its own, and graphify keeps its
# per-file AST extraction cache inside *that tree's* store directory, so the
# first build re-extracted every one of the ~2,000 files. Measured on
# 2026-12-01: root 21:55:41 -> graph.json 21:58:23, 162 s wall clock against
# the 120 s `refresh_timeout_s` budget — which is why `graph_*` calls inside a
# round worktree paid 120 s and refused with "timed out after 120.0s" (8
# refusals across 7 autocode sessions on 2026-11-30). The cache keys are
# portable: graphify hashes sha256(content + b"\x00" + the file's path
# relative to the root it was extracted from, lowercased), so two checkouts of
# one tree hold byte-identical keys. The fix is to start a cold build from a
# sibling store's cache.

_FAKE_AST_DIR = "cache/ast/v0.9.56-s2"      # graphify's v{version}-s{schema} layout


class _FakeGraphify:
    """A stand-in graphify that reports what it was handed at startup.

    Clause 1 is a claim about what the *child process* sees, so the stand-in is
    a real program and not a patched `asyncio`: `refresh` execs it, and it
    appends one JSON line per call recording its argv, `GRAPHIFY_OUT`, the
    entries under `$GRAPHIFY_OUT/cache/ast/`, whether a `stat-index.json` sits
    beside them, and whether the store already held a graph. On `update` it
    then writes `graph.json`, which is what a real build leaves behind.
    """

    def __init__(self, tmp_path: Path, doc: dict):
        self.log = tmp_path / "graphify-calls.jsonl"
        doc_path = tmp_path / "graphify-graph-doc.json"
        doc_path.write_text(json.dumps(doc), encoding="utf-8")
        self.binary = tmp_path / "fake-graphify"
        self.binary.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"DOC = json.loads(Path({str(doc_path)!r}).read_text(encoding='utf-8'))\n"
            f"log = Path({str(self.log)!r})\n"
            "out = Path(os.environ['GRAPHIFY_OUT'])\n"
            "ast = out / 'cache' / 'ast'\n"
            "files = [p for p in ast.rglob('*') if p.is_file()] if ast.is_dir() else []\n"
            "rec = {'argv': sys.argv[1:], 'graphify_out': str(out),\n"
            "       'ast_entries': sorted(p.name for p in files),\n"
            "       'ast_bytes': sum(p.stat().st_size for p in files),\n"
            "       'stat_index': (out / 'cache' / 'stat-index.json').is_file(),\n"
            "       'graph_existed': (out / 'graph.json').is_file()}\n"
            "with log.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(rec) + '\\n')\n"
            "if 'update' in sys.argv[1:]:\n"
            "    (out / 'graph.json').write_text(json.dumps(DOC), encoding='utf-8')\n",
            encoding="utf-8")
        self.binary.chmod(0o755)

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]


def _donor_store(name: str = "donor", *, ast_entries: int = 3,
                 stat_index: bool = True, graph: bool = True) -> Path:
    """A sibling store as a finished build leaves it, for seeding to read from.

    It carries no `root` file on purpose: `_prune_orphans` deletes a store whose
    recorded tree is gone, and a fixture store has no tree to record.
    """
    d = CG.CODE_GRAPH_DIR / name
    ast = d / _FAKE_AST_DIR
    ast.mkdir(parents=True, exist_ok=True)
    for i in range(ast_entries):
        (ast / f"{i:064x}.json").write_text(
            json.dumps({"nodes": [], "edges": [], "source_file": f"pkg/f{i}.py"}),
            encoding="utf-8")
    if stat_index:
        # Keys are the DONOR tree's absolute paths — useless, and worse than
        # useless if copied, so seeding must leave it behind.
        (d / "cache" / "stat-index.json").write_text(
            json.dumps({"/donor/tree/pkg/a.py": {"hashes": {"pkg/a.py": "a" * 64}}}),
            encoding="utf-8")
    if graph:
        (d / "graph.json").write_text(json.dumps(_graph_doc(commit="d0n0r" * 8)),
                                      encoding="utf-8")
    (d / "manifest.json").write_text(json.dumps({"files": {}}), encoding="utf-8")
    return d


def _donor_entries(donor: Path) -> set[str]:
    return {p.name for p in (donor / _FAKE_AST_DIR).iterdir()}


@pytest.fixture
def cold_repo(tmp_path):
    """A committed git tree with no graph at all — what a new SM_* worktree is."""
    root = tmp_path / "worktree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("def a():\n    pass\n")
    (root / "pkg" / "b.py").write_text("def b():\n    pass\n")
    _git(root.parent, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


async def test_a_cold_build_seeds_its_ast_cache_from_a_sibling_store(
        tmp_path, cold_repo, monkeypatch):
    """Clause 1: graphify starts with a non-empty cache/ast/ in its output dir."""
    from app.config import CONFIG
    head = _git(cold_repo, "rev-parse", "HEAD").stdout.strip()
    donor = _donor_store()
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    result = await CG.refresh(cold_repo)

    assert "error" not in result, result
    build = fake.calls()[0]
    assert build["graphify_out"] == str(CG.graph_dir_for(cold_repo))
    assert build["ast_entries"] == sorted(_donor_entries(donor)), \
        "the child process saw no seeded AST cache"
    assert build["ast_bytes"] > 0
    assert result["seeded_ast_cache"] == {"entries": 3, "from": donor.name}


async def test_seeding_copies_the_ast_cache_and_never_the_stat_index(
        tmp_path, cold_repo, monkeypatch):
    """Clause 2: only cache/ast/** moves; stat-index keys are the donor's paths."""
    from app.config import CONFIG
    head = _git(cold_repo, "rev-parse", "HEAD").stdout.strip()
    donor = _donor_store()
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    result = await CG.refresh(cold_repo)

    assert "error" not in result, result
    out_dir = CG.graph_dir_for(cold_repo)
    seeded = sorted(p.relative_to(out_dir / "cache").as_posix()
                    for p in (out_dir / "cache").rglob("*") if p.is_file())
    assert seeded == [f"ast/v0.9.56-s2/{name:064x}.json" for name in range(3)]
    assert not (out_dir / "cache" / "stat-index.json").exists(), \
        "its keys are the donor tree's absolute paths"
    assert not (out_dir / "manifest.json").exists()
    # What landed is the donor's extraction, byte for byte.
    first = f"{0:064x}.json"
    assert (out_dir / _FAKE_AST_DIR / first).read_text(encoding="utf-8") \
        == (donor / _FAKE_AST_DIR / first).read_text(encoding="utf-8")
    # And the child saw the cache without the index.
    assert fake.calls()[0]["stat_index"] is False


async def test_the_seeded_build_writes_its_own_graph_and_never_touches_the_donor_s(
        tmp_path, cold_repo, monkeypatch):
    """Clause 3: the graph stays per-tree; only the extraction cache is reused."""
    from app.config import CONFIG
    head = _git(cold_repo, "rev-parse", "HEAD").stdout.strip()
    donor = _donor_store()
    donor_graph = (donor / "graph.json").read_bytes()
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    result = await CG.refresh(cold_repo)

    assert "error" not in result, result
    out_dir = CG.graph_dir_for(cold_repo)
    assert out_dir != donor
    assert json.loads((out_dir / "graph.json").read_text())["built_at_commit"] == head
    assert (donor / "graph.json").read_bytes() == donor_graph
    assert result["root"] == str(cold_repo)
    assert result["built_at_commit"] == head
    assert result["nodes"] == len(_graph_doc()["nodes"])
    assert fake.calls()[0]["graph_existed"] is False


async def test_a_cold_build_with_no_donor_cache_runs_graphify_unchanged(
        tmp_path, cold_repo, monkeypatch):
    """Clause 4: no donor store -> same argv, same GRAPHIFY_OUT, one build."""
    from app.config import CONFIG
    head = _git(cold_repo, "rev-parse", "HEAD").stdout.strip()
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    result = await CG.refresh(cold_repo)

    assert "error" not in result, result
    calls = fake.calls()
    assert [c["argv"] for c in calls] == [
        ["update", str(cold_repo), "--no-cluster"],
        ["cluster-only", str(cold_repo), "--no-label", "--no-viz"]]
    assert {c["graphify_out"] for c in calls} == {str(CG.graph_dir_for(cold_repo))}
    assert all(c["ast_entries"] == [] and c["ast_bytes"] == 0 for c in calls)
    assert not (CG.graph_dir_for(cold_repo) / "cache").exists()
    # Same result dict as before the change: no seeding key appears.
    assert set(result) == {"root", "built_at_commit", "previous_commit",
                           "nodes", "edges", "seconds"}


async def test_a_sibling_store_with_no_ast_entries_is_not_a_donor(
        tmp_path, cold_repo, monkeypatch):
    """Clause 4's other arm: a store whose build timed out has an empty cache.

    Five of the six SM_* store dirs under ~/lloyd-data/code-graph/ looked like
    this on 2026-12-01 — `root` plus `.rebuild.lock` and nothing else.
    """
    from app.config import CONFIG
    head = _git(cold_repo, "rev-parse", "HEAD").stdout.strip()
    _donor_store(ast_entries=0, stat_index=False, graph=False)
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    result = await CG.refresh(cold_repo)

    assert "error" not in result, result
    assert fake.calls()[0]["ast_entries"] == []
    assert "seeded_ast_cache" not in result


async def test_a_root_that_already_has_a_graph_pays_no_seeding_copy(
        tmp_path, repo, monkeypatch):
    """Clause 5: both the refresh() and the ensure_graph() path skip seeding."""
    from app.config import CONFIG
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _donor_store()
    fake = _FakeGraphify(tmp_path, doc=_graph_doc(commit=head))
    monkeypatch.setitem(CONFIG, "code_graph", {"graphify_bin": str(fake.binary)})

    # ensure_graph(): the graph is at a dead commit, so it does rebuild.
    _write_graph(repo, _graph_doc(commit="deadbeef" * 5))
    CG._CACHE.clear()
    entry, _st, notes = await CG.ensure_graph(repo)
    assert entry is not None, notes
    assert fake.calls(), "ensure_graph did not rebuild the stale graph"

    # refresh(force=True): a rebuild asked for by name, on the same warm root.
    assert "error" not in await CG.refresh(repo, force=True)

    assert all(c["ast_entries"] == [] for c in fake.calls()), fake.calls()
    assert not (CG.graph_dir_for(repo) / "cache" / "ast").exists()


# ── implementation constraints ──────────────────────────────────────────────

def test_module_never_blocks_the_loop_with_subprocess_run():
    src = Path(CG.__file__).read_text()
    assert "subprocess.run(" not in src
    assert "subprocess.check_output(" not in src


def test_graphify_out_is_ignored_by_gitignore_not_info_exclude():
    """A build must not dirty the tree — the automod gate refuses a dirty one.

    `refresh` writes under the data root now, but graphify's default is still
    `<tree>/graphify-out`, so a hand-run `graphify update .` lands there."""
    from app.paths import LLOYD_HOME
    r = subprocess.run(
        ["git", "-C", str(LLOYD_HOME), "check-ignore", "-v",
         "graphify-out/GRAPH_REPORT.md"],
        capture_output=True, text=True, check=False)
    assert r.returncode == 0, "graphify-out/ is not ignored"
    source = r.stdout.split(":")[0]
    assert source.endswith(".gitignore"), \
        f"ignored by {source!r}, which a fresh clone or worktree would not have"


# ── where the graph lives (the data root, keyed by tree) ────────────────────

def test_a_graph_lives_under_the_data_root_keyed_by_its_tree(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    assert CG.graph_dir_for(a).parent == CG.CODE_GRAPH_DIR
    assert CG.graph_dir_for(a) != CG.graph_dir_for(b)
    assert not str(CG.graph_path_for(a)).startswith(str(a) + "/")


def test_a_symlinked_path_to_a_tree_names_the_same_graph(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    assert CG.graph_dir_for(tmp_path / "link") == CG.graph_dir_for(real)


def test_refresh_points_graphify_at_the_store_and_leaves_the_tree_clean(
        repo, monkeypatch):
    """Both graphify calls get GRAPHIFY_OUT, the graph lands there with its
    `root` file, and nothing appears in the tree — a new untracked directory
    there is what `stray_in_tree` and the automod gate both object to."""
    seen = []

    async def _fake(argv, *, cwd=None, timeout=30.0, env=None):
        seen.append((argv[1], (env or {}).get("GRAPHIFY_OUT")))
        if argv[1] == "update":
            out = Path(env["GRAPHIFY_OUT"])
            head = _git(repo, "rev-parse", "HEAD").stdout.strip()
            (out / "graph.json").write_text(json.dumps(_graph_doc(head)))
        return 0, "", ""

    monkeypatch.setattr(CG, "_exec_or_timeout", _fake)
    monkeypatch.setattr(CG, "_binary", lambda: "graphify")
    before = sorted(p.name for p in repo.iterdir())
    result = asyncio.run(CG.refresh(repo, force=True))

    want = str(CG.graph_dir_for(repo))
    assert seen == [("update", want), ("cluster-only", want)], seen
    assert "error" not in result, result
    assert (CG.graph_dir_for(repo) / CG.ROOT_FILENAME).read_text().strip() \
        == os.path.realpath(repo)
    assert sorted(p.name for p in repo.iterdir()) == before


def test_prune_drops_only_the_graphs_of_trees_that_are_gone(tmp_path):
    live, gone = tmp_path / "live", tmp_path / "gone"
    live.mkdir(); gone.mkdir()
    for root in (live, gone):
        d = CG.graph_dir_for(root)
        d.mkdir(parents=True)
        (d / CG.ROOT_FILENAME).write_text(os.path.realpath(root) + "\n")
        (d / CG.GRAPH_FILENAME).write_text("{}")
    foreign = CG.CODE_GRAPH_DIR / "not-written-by-refresh"
    foreign.mkdir()
    gone_dir = CG.graph_dir_for(gone)
    gone.rmdir()

    removed = CG._prune_orphans()

    assert removed == [os.path.realpath(tmp_path) + "/gone"]
    assert not gone_dir.exists()
    assert CG.graph_path_for(live).is_file()
    assert foreign.is_dir(), "a directory refresh did not write is not its to delete"


def test_a_build_without_a_commit_stamp_says_so(repo, monkeypatch):
    """Out of the tree, graphify's own fallback cannot find the repo, so the
    stamp comes only from `cluster-only`; a build that lost it must not pass
    silently as fresh-looking-but-always-stale."""
    async def _fake(argv, *, cwd=None, timeout=30.0, env=None):
        if argv[1] == "update":
            (Path(env["GRAPHIFY_OUT"]) / "graph.json").write_text(
                json.dumps(_graph_doc("")))
        return (0 if argv[1] == "update" else 1), "", "boom"

    monkeypatch.setattr(CG, "_exec_or_timeout", _fake)
    monkeypatch.setattr(CG, "_binary", lambda: "graphify")
    result = asyncio.run(CG.refresh(repo, force=True))
    assert "built_at_commit" in result.get("warning", ""), result
