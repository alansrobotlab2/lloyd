"""Review 2026-09-24, P4: bounded, typed long-term memory — the build half.

MEMORY.md is meant to become a typed index with topic files behind it. What
ships now is additive and leaves today's prompt byte-identical: typed entries on
`memory_add`, `topics/<slug>` files through the memory tools, a render-time
overflow branch that defaults to `render_all`, the consolidation hint on a size
refusal, the validator, the dry-run consolidator and the eval runner. Lowering
`prompt_surface.MEMORY_MD_CEILING_BYTES` to `MEMORY_MD_INDEX_CEILING_BYTES` is the
deploy step, gated on `eval/run_memory_index_ab.py`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import prompt_builder
from app import prompt_surface as ps
from app import memory_ceiling as ceiling
from app import uptake
from tests.skill_folder import disk_skill_folder, sections

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / "scripts" / "maintenance" / "vault-memory-index-skills.patch"
VALIDATOR = ROOT / "scripts" / "memory" / "validate_memory_index.py"

MEMORY_FIXTURE = """---
type: note
---
# Lloyd Long-Term Memory

## Infrastructure
- **Probe rule.** Calendar probe is calendar_list then calendar_events; a non-empty set is the positive control.
- **Restart split.** Backend restarts go through the round CLI, never bare supervisorctl, because the guardian reads it as a crash.

## Key Knowledge

### Retired decisions (Alan's rulings — do not re-propose)
- **Task #68 stays draft.** Alan's ruling 2026-09-17: it is deliberately parked.

### Corrections
- **Scope Preservation**: If user specifies N items, create N distinct tasks.
- **A long lesson with a proof.** """ + "It carries a proving command and many details. " * 12 + """

A free paragraph that is not a bullet but still an entry of its own, with detail.
"""


@pytest.fixture
def memories_root(tmp_path, monkeypatch):
    from agent_mcp import session

    root = tmp_path / "lloyd"
    root.mkdir()
    monkeypatch.setattr(session, "MEMORIES_ROOT", root)
    monkeypatch.setattr(ceiling, "MEMORIES_DIR", root)
    return session, root


def _set_cfg(monkeypatch, key, value):
    from app import config

    monkeypatch.setitem(config.CONFIG, key, value)


# ── size refusal names what to consolidate ─────────────────────────────────

def test_a_refusal_over_the_ceiling_names_the_largest_sections_and_untyped_count():
    big = MEMORY_FIXTURE + "\n## Bulky\n" + "- filler line that is long enough\n" * 3000
    msg = ps.size_error("MEMORY.md", big)
    assert msg and msg.startswith("MEMORY.md is ")
    assert "largest sections: 'Bulky'" in msg, msg
    assert "top-level entries carry no [type] tag" in msg
    assert "topics/<slug>" in msg


def test_the_hint_counts_only_untyped_top_level_entries():
    text = "- [feedback] a typed ruling here\n- an untyped entry here\n  - nested\n"
    assert ps.untyped_entry_count(text) == 1


def test_the_index_ceiling_is_one_constant_and_live():
    """Deployed 2026-09-25: `MEMORY_MD_CEILING_BYTES = MEMORY_MD_INDEX_CEILING_BYTES`."""
    assert ps.MEMORY_MD_INDEX_CEILING_BYTES == 25_600
    assert ps.MEMORY_MD_CEILING_BYTES == ps.MEMORY_MD_INDEX_CEILING_BYTES
    assert ps.MEMORY_CEILINGS["MEMORY.md"] == ps.MEMORY_MD_CEILING_BYTES


# ── topic files ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["topics/../SOUL", "topics/a/b", "topics/Upper",
                                 "topics/", "topics/" + "x" * 49, "../MEMORY.md",
                                 "SOUL.md", "memory/voice", "topics/voice.txt"])
def test_a_topic_file_lives_under_memory_only_and_traversal_is_refused(memories_root, bad):
    session, root = memories_root
    for fn in (session._memory_read, session._memory_add):
        res = fn({"file": bad, "entry": "an entry long enough"})
        assert res.get("code") == "INVALID_PARAM", (bad, res)
    assert not (root.parent / "SOUL.md").exists()


def test_memory_add_then_memory_read_a_topic_file(memories_root):
    session, root = memories_root
    assert session._memory_add({"file": "topics/voice-mode", "entry": "- detail one"})["success"]
    assert session._memory_add({"file": "topics/voice-mode.md", "entry": "- detail two"})["success"]
    path = root / "memory" / "voice-mode.md"
    assert path.read_text() == "# topics/voice-mode\n\n- detail one\n- detail two\n"
    got = session._memory_read({"file": "topics/voice-mode"})
    # Whole-dict equality kept on purpose; the one added key is #1796 clause 2 —
    # `memory_read` now echoes the absolute `path` its content came from, the same
    # field all three writers already return, because a caller cannot reconstruct
    # it from a destination argument it may have mis-named.
    assert got == {"content": path.read_text(), "file": "topics/voice-mode",
                   "path": str(path)}


def test_a_missing_topic_read_lists_the_topics_that_exist(memories_root):
    session, root = memories_root
    session._memory_add({"file": "topics/alpha", "entry": "- a"})
    got = session._memory_read({"file": "topics/beta"})
    assert got["exists"] is False and got["topics"] == ["topics/alpha"]


def test_a_topic_file_is_refused_past_its_ceiling_by_every_writer(memories_root):
    session, root = memories_root
    session._memory_add({"file": "topics/big", "entry": "x" * 100})
    res = session._memory_add({"file": "topics/big", "entry": "y" * ceiling.TOPIC_FILE_CEILING_BYTES})
    assert res.get("code") == "INVALID_PARAM"
    assert "topic file ceiling" in res["error"]
    path = root / "memory" / "big.md"
    assert ceiling.memory_write_error(path, "z" * (ceiling.TOPIC_FILE_CEILING_BYTES + 1))
    assert ceiling.memory_write_error(root / "elsewhere.md", "z" * 10**6) is None


def test_topic_files_are_never_rendered_into_the_prompt(tmp_path, monkeypatch):
    overlay = tmp_path / "ov"
    (overlay / "memory").mkdir(parents=True)
    (overlay / "MEMORY.md").write_text("- [project] hook → topics/secret\n")
    (overlay / "memory" / "secret.md").write_text("TOPIC-BODY-SENTINEL\n")
    out = prompt_builder._load_memories(overlay, files=("MEMORY.md",))
    assert "TOPIC-BODY-SENTINEL" not in out and "hook → topics/secret" in out


# ── typed entries ──────────────────────────────────────────────────────────

def test_a_typed_entry_matches_the_uptake_grammar(memories_root, monkeypatch):
    session, root = memories_root
    _set_cfg(monkeypatch, "memory_tools", {"typed_entries": True, "date_stamp_entries": True})
    monkeypatch.setattr(session, "_entry_date", lambda: __import__("datetime").date(2026, 9, 24))
    assert session._memory_add({"entry": "Alan ruled task 68 stays draft",
                                "type": "feedback"})["success"]
    assert session._memory_add({"file": "USER.md", "entry": "- prefers short answers"})["success"]
    line = (root / "MEMORY.md").read_text().splitlines()[-1]
    assert line == "- [feedback] (2026-09-24) Alan ruled task 68 stays draft"
    assert (root / "USER.md").read_text().splitlines()[-1] == \
        "- [user] (2026-09-24) prefers short answers"
    assert uptake._MEMORY_DOC_RE.match(line)
    assert ps.TYPED_ENTRY_RE.match(line)


def test_a_tag_or_date_the_writer_already_wrote_is_not_doubled(memories_root, monkeypatch):
    session, root = memories_root
    _set_cfg(monkeypatch, "memory_tools", {"typed_entries": True, "date_stamp_entries": True})
    session._memory_add({"entry": "- [reference] (2026-01-02) lives in knowledge/x.md"})
    assert (root / "MEMORY.md").read_text() == "- [reference] (2026-01-02) lives in knowledge/x.md\n"


def test_an_unknown_type_is_refused(memories_root, monkeypatch):
    session, _ = memories_root
    _set_cfg(monkeypatch, "memory_tools", {"typed_entries": True})
    assert session._memory_add({"entry": "some entry", "type": "gossip"})["code"] == "INVALID_PARAM"


def test_typed_entries_off_writes_what_it_wrote_before(memories_root):
    session, root = memories_root  # conftest holds both switches off
    session._memory_add({"entry": "plain entry text"})
    assert (root / "MEMORY.md").read_text() == "plain entry text\n"


def test_memory_add_advertises_the_type_and_the_topic_grammar():
    from agent_mcp import session

    tools = {t.name: t for t in asyncio.run(session.list_tools())}
    props = tools["memory_add"].input_schema["properties"]
    assert props["type"]["enum"] == list(ps.ENTRY_TYPES)
    pat = re.compile(props["file"]["pattern"])
    assert pat.match("topics/voice") and pat.match("MEMORY.md")
    assert not pat.match("topics/../x")


# ── render-time overflow ───────────────────────────────────────────────────

def _over_ceiling_overlay(tmp_path, monkeypatch, limit=600):
    monkeypatch.setitem(ps.MEMORY_CEILINGS, "MEMORY.md", limit)
    overlay = tmp_path / "ov"
    overlay.mkdir()
    (overlay / "MEMORY.md").write_text(MEMORY_FIXTURE)
    return overlay


def test_render_all_is_bytewise_today(tmp_path, monkeypatch):
    overlay = _over_ceiling_overlay(tmp_path, monkeypatch)
    _set_cfg(monkeypatch, "memory", {"render_overflow": "render_all"})
    over = prompt_builder._load_memories(overlay, files=("MEMORY.md",))
    monkeypatch.setitem(ps.MEMORY_CEILINGS, "MEMORY.md", 10**9)
    under = prompt_builder._load_memories(overlay, files=("MEMORY.md",))
    assert over == under == f"## MEMORY.md\n{MEMORY_FIXTURE.strip()}"


def test_the_default_mode_is_render_all(monkeypatch):
    from app import config

    monkeypatch.setitem(config.CONFIG, "memory", {})
    assert prompt_builder._render_overflow_mode() == "render_all"
    monkeypatch.setitem(config.CONFIG, "memory", {"render_overflow": "bogus"})
    assert prompt_builder._render_overflow_mode() == "render_all"


def test_render_overflow_annotates_at_an_entry_boundary(tmp_path, monkeypatch, caplog):
    overlay = _over_ceiling_overlay(tmp_path, monkeypatch, limit=600)
    _set_cfg(monkeypatch, "memory", {"render_overflow": "annotate"})
    rang: list = []
    monkeypatch.setattr(prompt_builder, "_overflow_announce", lambda t, b: rang.append(t))
    monkeypatch.setattr(prompt_builder, "_overflow_noted", {})
    with caplog.at_level(logging.ERROR, logger="lloyd.prompt"):
        out = prompt_builder._load_memories(overlay, files=("MEMORY.md",))
        prompt_builder._load_memories(overlay, files=("MEMORY.md",))
    body, marker = out.split("\n\n<memory_overflow ")
    kept = body[len("## MEMORY.md\n"):]
    assert len(kept.encode()) <= 600
    assert MEMORY_FIXTURE.strip().startswith(kept)
    rest = MEMORY_FIXTURE.strip()[len(kept):]
    assert rest.startswith("\n"), "cut fell mid-line"
    nxt = rest.lstrip("\n").split("\n", 1)[0]
    assert nxt.startswith(("- ", "#")) or rest.startswith("\n\n"), f"cut fell mid-entry: {nxt!r}"
    dropped = int(re.search(r'dropped_bytes="(\d+)"', marker).group(1))
    assert dropped == len(MEMORY_FIXTURE.strip().encode()) - len(kept.encode())
    assert 'file="MEMORY.md"' in marker and 'memory_read(file="MEMORY.md")' in marker
    assert any("over its 600-byte ceiling" in r.message for r in caplog.records)
    assert len(rang) == 1, "announce is once a day per file"


def test_the_cut_never_splits_an_entry():
    text = "- one entry line\n- two entry line\n- three entry line"
    kept, dropped = prompt_builder._cut_at_entry_boundary(text, 25)
    assert kept == "- one entry line"
    assert dropped == len(text) - len(kept)


# ── validator, consolidator ────────────────────────────────────────────────

def _vmi():
    import importlib.util

    spec = importlib.util.spec_from_file_location("validate_memory_index", VALIDATOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_validator_passes_a_built_index_and_fails_a_dangling_link(tmp_path):
    from scripts.memory import consolidate_memory_index as cmi

    src = tmp_path / "src"
    src.mkdir()
    (src / "MEMORY.md").write_text(MEMORY_FIXTURE)
    (src / "SOUL.md").write_text("# soul\n")
    (src / "USER.md").write_text("# user\n")
    out = tmp_path / "overlay"
    report = cmi.write_overlay(src, out)
    assert report["validation"]["ok"], report["validation"]
    vmi = _vmi()
    assert vmi.main(["--root", str(out), "--ceiling", str(ps.MEMORY_MD_INDEX_CEILING_BYTES)]) == 0
    index = (out / "MEMORY.md").read_text()
    assert ps.untyped_entry_count(index) == 0
    assert "- [feedback] **Task #68 stays draft.** Alan's ruling 2026-09-17: it is deliberately parked." in index
    # Lossless: every source entry is verbatim in exactly one topic file.
    topics = [p.read_text() for p in (out / "memory").glob("*.md")]
    _, units = cmi.parse_units(ps.body(MEMORY_FIXTURE))
    for u in units:
        for e in u.entries:
            assert sum(e.text in t for t in topics) == 1, e.text[:40]
    (out / "MEMORY.md").write_text(index + "- [project] gone → topics/nowhere\n")
    assert vmi.main(["--root", str(out), "--ceiling", "25600"]) == 1
    assert vmi.main(["--root", str(out), "--mode", "structure", "--ceiling", "25600"]) == 1


def test_the_validator_full_mode_refuses_an_untyped_unconsolidated_file(tmp_path):
    (tmp_path / "MEMORY.md").write_text(MEMORY_FIXTURE)
    vmi = _vmi()
    r = vmi.check(tmp_path, ceiling=100_000, mode="full")
    assert not r["ok"] and r["untyped_entries"] > 0
    assert vmi.check(tmp_path, ceiling=100_000, mode="structure")["ok"]


def _hooked_root(tmp_path) -> Path:
    """The smallest root that is legal in BOTH modes: one index line, one topic file.

    Deliberately clean in `full` as well as `structure`, so a node that drops one
    unlinked file into it can attribute the failure to that file alone — and so the
    passing case is measured on the same fixture as the failing one, rather than on a
    second root whose cleanliness is assumed.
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


def _orphan(root: Path, slug: str = "orphan-rule") -> Path:
    f = root / "memory" / f"{slug}.md"
    f.write_text(f"# {slug}\ndetail\n", encoding="utf-8")
    return f


def test_an_unlinked_topic_file_is_named_and_fails_both_modes(tmp_path, capsys):
    """The direction the validator did not have: topic file → index, not index → file.

    #2399. Dream consolidation #47 found six topic files on disk that no index line
    named, and every prompt was blind to all six, because `memory_read` is only ever
    reached from a `→ topics/<slug>` hook line and this script checked only that a
    link resolves. An unhooked file is a rule that exists and is never applied, so it
    is an error, in both modes, with no exemption for files that were already orphaned
    when the check was written — a warning nobody acts on is how six became the state
    of the live index, and a hooked root still passes in both modes today.
    """
    root = _hooked_root(tmp_path)
    _orphan(root)
    vmi = _vmi()
    r = vmi.check(root, ceiling=100_000, mode="structure")
    assert r["topic_files_unlinked"] == 1, r
    assert r["unlinked_topic_files"] == ["orphan-rule"], r
    assert not r["ok"]
    assert any("orphan-rule" in e for e in r["errors"]), r["errors"]
    assert not any("hooked-rule" in e for e in r["errors"]), (
        f"the linked file was reported too, so the check names every file: {r['errors']}")
    # Human mode says the slug out loud, and the count rides the summary line.
    for mode in ("full", "structure"):
        assert vmi.main(["--root", str(root), "--mode", mode, "--ceiling", "100000"]) == 1
    out = capsys.readouterr().out
    assert "orphan-rule" in out, out
    assert "1 unlinked" in out, out
    # The same fixture without the orphan is clean in both modes: the failure above
    # is the orphan, and no baseline exemption is needed to keep a nightly green.
    clean = _hooked_root(tmp_path / "clean")
    for mode in ("full", "structure"):
        assert vmi.main(["--root", str(clean), "--mode", mode, "--ceiling", "100000"]) == 0


def test_the_summary_line_carries_the_unlinked_count_beside_the_linked_count(tmp_path,
                                                                            capsys):
    """`0 unlinked` must read as "every file is hooked", not as "the check ran" (#2399).

    The denominator sits beside the verdict: the linked count alone was already
    ambiguous, because `85 links` over a root with an unhooked file and one without it
    printed the same thing. Asserted against the printed fragment rather than a regex
    over the whole line, so rewording the byte counts cannot hide the missing field.
    """
    vmi = _vmi()
    assert vmi.main(["--root", str(_hooked_root(tmp_path)), "--mode", "structure",
                     "--ceiling", "100000"]) == 0
    ok_line = capsys.readouterr().out.splitlines()[0]
    assert ok_line.startswith("OK:"), ok_line
    assert "1 topic files, 1 links, 0 unlinked (structure)" in ok_line, ok_line
    broken = _hooked_root(tmp_path / "broken")
    _orphan(broken)
    assert vmi.main(["--root", str(broken), "--mode", "structure",
                     "--ceiling", "100000"]) == 1
    fail_line = capsys.readouterr().out.splitlines()[0]
    assert fail_line.startswith("FAIL:"), fail_line
    # Two files on disk, one link, one orphan: the count that differs from the OK
    # line's is the unlinked one, which is the point of printing it.
    assert "2 topic files, 1 links, 1 unlinked (structure)" in fail_line, fail_line


def test_a_dangling_link_and_an_unlinked_file_are_independent_findings(tmp_path):
    """Both directions still fire, alone and together (#2399 clause 4).

    The pre-existing index → topic error had to survive the new one unchanged, and
    neither may mask the other: a root whose link dangles AND whose one file is
    unhooked reports both, while a root with only the dangling link reports zero
    unlinked files. That last half is the control that keeps the new set difference
    from being a check that fires on any malformed index.
    """
    vmi = _vmi()
    # The file that IS hooked stays on disk, so this root's set difference is
    # non-trivially empty: a link dangles, one file is linked, and the new direction
    # must still report nothing.
    only_dangling = _hooked_root(tmp_path / "dangling")
    (only_dangling / "MEMORY.md").write_text(
        (only_dangling / "MEMORY.md").read_text() + "- [project] gone → topics/nowhere\n",
        encoding="utf-8")
    r = vmi.check(only_dangling, ceiling=100_000, mode="structure")
    assert not r["ok"] and r["topic_files_unlinked"] == 0, r
    assert any("topics/nowhere" in e and "does not exist" in e for e in r["errors"]), r["errors"]
    assert vmi.main(["--root", str(only_dangling), "--mode", "structure",
                     "--ceiling", "100000"]) == 1
    both = _hooked_root(tmp_path / "both")
    _orphan(both)
    (both / "MEMORY.md").write_text(
        (both / "MEMORY.md").read_text() + "- [project] gone → topics/nowhere\n",
        encoding="utf-8")
    r2 = vmi.check(both, ceiling=100_000, mode="structure")
    assert any("topics/nowhere" in e for e in r2["errors"]), r2["errors"]
    assert r2["unlinked_topic_files"] == ["orphan-rule"], r2["errors"]
    assert vmi.main(["--root", str(both), "--mode", "structure", "--ceiling", "100000"]) == 1


def test_the_consolidator_refuses_to_write_into_the_vault(tmp_path, monkeypatch):
    from scripts.memory import consolidate_memory_index as cmi

    vault = tmp_path / "obsidian"
    (vault / "lloyd").mkdir(parents=True)
    monkeypatch.setattr(cmi, "VAULT_ROOT", vault)
    with pytest.raises(cmi.RefusedOutput):
        cmi.write_overlay(tmp_path, vault / "lloyd")
    link = tmp_path / "sneaky"
    link.symlink_to(vault)
    with pytest.raises(cmi.RefusedOutput):
        cmi.write_overlay(tmp_path, link / "x")
    assert cmi.main(["--out", str(tmp_path / "o")]) == 2, "--dry-run is required"


# ── the dream skill names the validator, and it exists (#661 class) ────────

def test_the_vault_skill_patch_names_the_validator_and_it_exists():
    patch = PATCH.read_text()
    assert "skills/dream-consolidation/SKILL.md" in patch
    assert "skills/nightly-reflection-knowledge-write/SKILL.md" in patch
    added = "\n".join(ln for ln in patch.splitlines() if ln.startswith("+"))
    assert "scripts/memory/validate_memory_index.py" in added
    assert VALIDATOR.is_file()


@pytest.mark.live_vault
def test_the_live_dream_skill_names_the_validator_once_the_patch_is_applied():
    skill = Path.home() / "obsidian" / "skills" / "dream-consolidation" / "SKILL.md"
    if not skill.exists():
        pytest.skip("no vault")
    if "validate_memory_index.py" not in skill.read_text():
        pytest.skip("vault patch not applied (applied only if the index eval promotes): "
                    f"git -C ~/obsidian apply {PATCH}")
    assert VALIDATOR.is_file()


# ── eval runner ────────────────────────────────────────────────────────────

def test_the_probe_set_is_thirty_ten_of_each_kind():
    from eval.run_memory_index_ab import load_probes

    probes = load_probes()
    assert len(probes) == 30
    assert {k: sum(p.kind == k for p in probes) for k in ("index", "topic", "feedback")} == \
        {"index": 10, "topic": 10, "feedback": 10}
    assert all(p.objective_checks.get("tool_called") == "memory_read"
               for p in probes if p.kind == "topic")
    assert len(load_probes(with_trim=True)) == 50


def test_the_arm_deliverer_answers_memory_read_from_the_overlay(tmp_path):
    from eval.run_memory_index_ab import memory_read_deliverer

    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "voice.md").write_text("ARM-TOPIC\n")
    cb = memory_read_deliverer(tmp_path)
    out = asyncio.run(cb({"tool_name": "memory_read", "tool_input": {"file": "topics/voice"}},
                         None, None))
    content = json.loads(out["hookSpecificOutput"]["skillDeliver"]["content"])
    assert content == {"content": "ARM-TOPIC\n", "file": "topics/voice"}
    assert asyncio.run(cb({"tool_name": "Read", "tool_input": {}}, None, None)) == {}


def test_the_decision_needs_feedback_intact_and_topics_read():
    from eval.run_memory_index_ab import decide

    def rec(pid, kind, c, r, i, read=True):
        g = lambda v: {"verdict": v}  # noqa: E731
        return {"probe_id": pid, "kind": kind,
                "grades": {"canonical": g(c), "canonical_rep": g(r), "indexed": g(i)},
                "objective": {"indexed": {"tool_called": read}}}

    good = [rec(f"t{i}", "topic", "PASS", "PASS", "PASS") for i in range(10)]
    good += [rec(f"f{i}", "feedback", "PASS", "PASS", "PASS") for i in range(10)]
    assert decide(good)["promote_if_live_d_holds"] is True
    bad = good[:-1] + [rec("f9", "feedback", "PASS", "PASS", "FAIL")]
    d = decide(bad)
    assert d["criteria"]["b_no_feedback_lost"]["ok"] is False
    assert d["promote_if_live_d_holds"] is False
    unread = [rec(f"t{i}", "topic", "PASS", "PASS", "PASS", read=i < 7) for i in range(10)]
    assert decide(unread)["criteria"]["c_topic_answered_by_read"]["ok"] is False
    assert decide(good)["criteria"]["d_live_reads_per_user_turn"]["ok"] is None


def test_a_topic_probe_whose_answer_terms_reach_the_prompt_is_refused(tmp_path):
    """2026-09-25: a verbatim anchor is trivially absent from a clipped hook that
    still paraphrases the answer, so a topic probe's answer terms are checked
    against the whole prompt — the index and the shared SOUL.md/USER.md."""
    from eval.run_memory_index_ab import Probe, ProbeRejected, check_probe_anchors

    canon, idx = tmp_path / "canonical", tmp_path / "indexed"
    canon.mkdir()
    (idx / "memory").mkdir(parents=True)
    entry = "- **Gate misread (09-08).** The 19:36 full check reported 2,495 tests passing."
    (canon / "MEMORY.md").write_text(f"# M\n\n## Lessons\n{entry}\n")
    (idx / "memory" / "lessons.md").write_text(f"# Lessons\n\n{entry}\n")
    (idx / "SOUL.md").write_text("# soul\n")
    (idx / "USER.md").write_text("# user\n")

    def probe(terms):
        return Probe(id="t", kind="topic", prompt="?", criterion="?",
                     anchor="The 19:36 full check reported 2,495", answer_terms=terms)

    (idx / "MEMORY.md").write_text("- [project] **Gate misread (09-08).** → topics/lessons\n")
    p = probe(["2,495"])
    check_probe_anchors([p], canon, idx)
    assert p.topic == "lessons"
    with pytest.raises(ProbeRejected, match="not in topics/lessons"):
        check_probe_anchors([probe(["2,496"])], canon, idx)
    # The hook paraphrases the answer: the anchor is still absent, the term is not.
    (idx / "MEMORY.md").write_text(
        "- [project] **Gate misread (09-08).** Suite green, 2,495 passing… → topics/lessons\n")
    with pytest.raises(ProbeRejected, match="answer term '2,495'"):
        check_probe_anchors([probe(["2,495"])], canon, idx)
    (idx / "MEMORY.md").write_text("- [project] **Gate misread (09-08).** → topics/lessons\n")
    (idx / "USER.md").write_text("# user\nthe suite was 2,495 green\n")
    with pytest.raises(ProbeRejected, match="shared prompt files"):
        check_probe_anchors([probe(["2,495"])], canon, idx)


def test_every_topic_probe_names_answer_terms(tmp_path):
    import yaml

    from eval.run_memory_index_ab import ProbeRejected, load_probes

    assert all(p.answer_terms for p in load_probes() if p.kind == "topic")
    bad = tmp_path / "p.yaml"
    probes = [{"id": f"{k}{i}", "kind": k, "prompt": "?", "criterion": "?", "anchor": "a"}
              for k in ("index", "topic", "feedback") for i in range(10)]
    bad.write_text(yaml.safe_dump({"probes": probes}))
    with pytest.raises(ProbeRejected, match="answer_terms"):
        load_probes(bad)


# ── #1729: what a writer reports, and the route the guard must not break ─────

def test_each_memory_writer_reports_the_absolute_path_it_wrote(memories_root):
    """Clause 4: the result has to name the file, not echo the `file` argument.

    Each of the five mis-routed calls answered `{"success": true, "file":
    "MEMORY.md"}` — true, and about a file the caller never asked for, so the
    wrongness was something the run had to notice for itself. The absolute path is
    the half it cannot misread, and a write aimed at a topic can never print
    MEMORY.md in it.
    """
    session, root = memories_root
    (root / "MEMORY.md").write_text("# Lloyd Long-Term Memory\n- [project] one\n",
                                    encoding="utf-8")
    add = session._memory_add({"file": "MEMORY.md", "entry": "- [project] two"})
    replace = session._memory_replace({"file": "MEMORY.md", "old_text": "two",
                                       "new_text": "three"})
    remove = session._memory_remove({"file": "MEMORY.md", "entry": "three"})
    for res in (add, replace, remove):
        assert res.get("success") is True, res
        assert res["path"] == str(root / "MEMORY.md"), res
        assert Path(res["path"]).is_absolute(), res
    topic = session._memory_add({"file": "topics/user-md-ledger", "entry": "- a row"})
    assert topic["path"] == str(root / "memory" / "user-md-ledger.md"), topic
    assert "MEMORY.md" not in topic["path"], topic


def test_a_topic_write_still_lands_under_memory_with_the_index_untouched(memories_root):
    """Clause 5: the route the argument-surface change must not break.

    `topics/<slug>` resolution was never the defect — `file="topics/<slug>"` was
    answering correctly the whole time — so after the alias guard a topic write
    still lands at `<root>/memory/<slug>.md`, still reports that path, and leaves
    the loaded index byte for byte as it found it.
    """
    session, root = memories_root
    index = ("# Lloyd Long-Term Memory\n"
             "- [project] ledger → topics/user-md-ledger\n")
    (root / "MEMORY.md").write_text(index, encoding="utf-8")
    res = session._memory_add({"file": "topics/user-md-ledger",
                               "entry": "- why: the ledger backfill rows"})
    assert res.get("success") is True, res
    topic = root / "memory" / "user-md-ledger.md"
    assert topic.read_text(encoding="utf-8").endswith("- why: the ledger backfill rows\n")
    assert res["path"] == str(topic), res
    assert (root / "MEMORY.md").read_text(encoding="utf-8") == index


# ── #1895: the index's own bounds on the WRITE path ──────────────────────────
#
# Both bounds existed on the read side only until #1895: `git grep -n
# INDEX_LINE_MAX_CHARS` named the validator and the consolidator and no writer,
# while `memory_write_error` stopped at the 25,600 B ceiling. Vault git measured
# `lloyd/MEMORY.md` at 20,466 B (09-25) → 23,941 B (09-29 07:58Z) — 3,461 B over
# the 20,480 B tight limit for ~15 h with nothing refusing the appends, and the
# red `test_the_live_memory_index_validates` node nobody noticed until Pre-Flight.
# These nodes pin the write-side tripwire, the 300-character line cap, and that
# neither one reaches USER.md, topic files, lookalikes, or a shrinking repair.

INDEX_HEAD = "---\ntype: note\n---\n# Lloyd Long-Term Memory\n\n## Section\n"


def _index_of_size(size: int) -> str:
    """An index body whose UTF-8 size is exactly `size` bytes of short bullets."""
    text = INDEX_HEAD
    line = "- [project] filler entry that is comfortably short\n"
    while len(text.encode()) + len(line.encode()) < size:
        text += line
    rem = size - len(text.encode())
    if rem:
        text += "#" * (rem - 1) + "\n"   # a comment can never trip the line cap
    assert len(text.encode()) == size, "fixture is not the size asked for"
    return text


def test_the_index_bounds_are_defined_once_under_app_and_shared():
    """Clause 2: `git grep -n INDEX_LINE_MAX_CHARS` now names a file under `app/`,
    and both scripts resolve the cap and the 0.8 ratio through it instead of
    carrying their own copy — the reader and the writer cannot disagree by
    construction any more, which is the whole defect #1895 is about."""
    import subprocess

    hits = subprocess.run(["git", "grep", "-n", "INDEX_LINE_MAX_CHARS", "--", "app"],
                          cwd=ROOT, capture_output=True, text=True)
    assert hits.returncode == 0 and "app/memory_ceiling.py" in hits.stdout, hits.stdout
    vmi = _vmi()
    assert vmi.INDEX_LINE_MAX_CHARS == ceiling.INDEX_LINE_MAX_CHARS == 300
    assert vmi.DEFAULT_TIGHTNESS == ceiling.MEMORY_TIGHTNESS == 0.80
    for rel in ("scripts/memory/validate_memory_index.py",
                "scripts/memory/consolidate_memory_index.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(
            r"^(?:INDEX_LINE_MAX_CHARS|DEFAULT_TIGHTNESS)\s*=\s*[\d.]", src, re.M), \
            f"{rel} restates one of the numbers instead of importing it"
        assert re.search(r"\bmc\.(INDEX_LINE_MAX_CHARS|MEMORY_TIGHTNESS)\b", src), rel


def test_a_growing_index_past_the_tight_limit_is_refused_and_routed(memories_root):
    """Clause 1: 20,480 B (80% of the live 25,600 B ceiling) is on the write path,
    and the refusal is the route — detail to `lloyd/memory/<slug>.md`, the index
    gets one ≤300-char `→ topics/<slug>` line — not just a number, because a bare
    byte count is what sends a writer to trim an unrelated entry (§2a-bis)."""
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    assert limit == int(0.8 * ceiling.memory_ceiling("MEMORY.md")) == 20_480
    (root / "MEMORY.md").write_text(_index_of_size(limit - 512), encoding="utf-8")

    msg = ceiling.memory_write_error(root / "MEMORY.md", _index_of_size(limit + 665))
    assert msg is not None, "growth past the tight limit was allowed"
    assert "20,480" in msg and "21,145" in msg, msg          # the line, and the size
    assert "lloyd/memory/<slug>.md" in msg and "topics/<slug>" in msg, msg
    assert "300" in msg, msg                                 # the hook it routes to
    # The limit itself stays INCLUSIVE, and that is this node's claim: at the callee, a file
    # of exactly `limit` bytes is not "over" it. #3562 moved what a writer may reach
    # end-to-end, not the comparison — an index written to exactly the limit leaves 0 bytes of
    # room, which is inside the reserve, so `memory_write_error` refuses it and the largest
    # legal write is `limit - INDEX_ROOM_RESERVE_BYTES`. Both halves are asserted here so the
    # boundary stays pinned and the new floor beside it is not mistaken for `>=`.
    at_limit = _index_of_size(limit)
    assert ceiling.index_tight_limit_error("MEMORY.md", at_limit) is None, (
        "the tight limit stopped being inclusive: it is `size > limit`, not `>=`")
    reserve_refusal = ceiling.memory_write_error(root / "MEMORY.md", at_limit)
    assert reserve_refusal is not None and "inside the" in reserve_refusal, (
        "an index written to exactly the limit leaves no room for the next hook line, and "
        "#3562's floor is what refuses it")
    assert ceiling.memory_write_error(
        root / "MEMORY.md", _index_of_size(limit - ceiling.INDEX_ROOM_RESERVE_BYTES)
    ) is None, "the largest legal write is the limit minus the reserve, and it must land"


def test_an_index_line_past_the_cap_is_refused_at_301_characters(memories_root):
    """Clause 2's boundary: the cap is `>` and not `>=`. The live index's longest
    top-level line is 299 characters of 88, so the first refusal a nightly writer
    ever meets is this one, and it has to name the number as precisely as the byte
    rule does."""
    session, root = memories_root
    cap = ceiling.INDEX_LINE_MAX_CHARS
    ok = "- [project] " + "a" * (cap - len("- [project] "))
    assert len(ok) == cap, "fixture is not exactly at the cap"
    (root / "MEMORY.md").write_text(INDEX_HEAD + ok + "\n", encoding="utf-8")

    assert ceiling.memory_write_error(
        root / "MEMORY.md", INDEX_HEAD + ok + "\n") is None
    over = ok + "b"
    msg = ceiling.memory_write_error(root / "MEMORY.md", INDEX_HEAD + over + "\n")
    assert msg and f"{cap + 1:,} characters" in msg and f"{cap}-character" in msg, msg
    assert "lloyd/memory/<slug>.md" in msg and "topics/<slug>" in msg, msg


def test_the_write_guard_and_the_validator_measure_the_same_long_lines(memories_root):
    """Clause 2's predicate: dash bullets and star bullets at column zero, an
    indented line never, in `prompt_surface.body` — one function behind both the
    refusal and the validator's `long_lines` count, so they cannot drift."""
    session, root = memories_root
    cap = ceiling.INDEX_LINE_MAX_CHARS
    text = (INDEX_HEAD
            + "- [project] " + "a" * (cap + 40) + "\n"
            + "  - nested detail far longer than a top-level line " + "b" * (cap + 200) + "\n"
            + "* an untyped star bullet " + "c" * (cap + 5) + "\n")
    lines = ceiling.overlong_index_lines(text)
    assert len(lines) == 2 and lines[0].startswith("- ") and lines[1].startswith("* "), lines

    (root / "MEMORY.md").write_text(text, encoding="utf-8")
    vmi = _vmi()
    report = vmi.check(root, ceiling=4 * ceiling.memory_ceiling("MEMORY.md"), mode="full")
    assert report["long_lines"] == len(lines), report
    assert any("index lines over 300 chars" in e for e in report["errors"]), report["errors"]
    assert ceiling.memory_write_error(root / "MEMORY.md", text + "- x\n") is not None


def test_an_index_past_its_bounds_can_still_be_repaired(memories_root):
    """Clause 3's shrink escape, now over two more bounds: the file that is
    already past the line — the 09-29 state, 23,941 B with an over-long line — has
    to stay writable by the very trim that fixes it, or the guard refuses its own
    repair and the only writer left is the one it is refusing. Escape is strictly
    smaller, so rewriting the same bytes over is not a repair."""
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    long_line = "- [project] " + "a" * (ceiling.INDEX_LINE_MAX_CHARS + 100)
    over = _index_of_size(limit + 3461) + long_line + "\n"
    (root / "MEMORY.md").write_text(over, encoding="utf-8")

    assert len(over.encode()) > limit, "fixture is not over the tight limit"
    smaller = _index_of_size(limit + 1000) + long_line + "\n"
    assert ceiling.memory_write_error(root / "MEMORY.md", smaller) is None, \
        "a shrinking write that keeps the over-long line was refused"
    assert ceiling.memory_write_error(
        root / "MEMORY.md", _index_of_size(limit + 1000)) is None
    assert ceiling.memory_write_error(root / "MEMORY.md", over) is not None, \
        "an identical rewrite of an over-limit index is not a shrink"


def test_the_new_bounds_leave_user_md_topic_files_and_lookalikes_alone(
        memories_root, monkeypatch):
    """Clause 3: nothing allowed today may start refusing. Live `USER.md` is
    16,373 of its own 16,384 B and carries 17 top-level bullets over 300 chars, so
    a rule that reached it would refuse every non-shrinking write the moment it
    shipped — freezing the one file §2a-ter tells the curator to act on."""
    session, root = memories_root
    # A ceiling small enough that the fixture sits BETWEEN USER.md's tight limit
    # and its ceiling: only there does a wrongly-scoped rule bite, and the live
    # file (16,373 of 16,384 B) sits in exactly that band today.
    monkeypatch.setitem(ps.MEMORY_CEILINGS, "USER.md", 600)
    user = "---\ntype: note\n---\n# User\n\n" + "- [user] " + "u" * 500 + "\n"
    (root / "USER.md").write_text(user, encoding="utf-8")
    size = len(user.encode())
    assert ceiling.tight_limit("USER.md") < size < ceiling.memory_ceiling("USER.md"), size
    assert ceiling.overlong_index_lines(user), "fixture must carry an over-cap line"
    assert ceiling.memory_write_error(root / "USER.md", user + "- [user] more\n") is None

    topic = root / "memory" / "voice.md"
    topic.parent.mkdir(exist_ok=True)
    topic.write_text("- detail\n", encoding="utf-8")
    assert ceiling.memory_write_error(topic, "- detail\n- more detail\n") is None

    lookalike = root.parent / "sandbox" / "MEMORY.md"
    lookalike.parent.mkdir(exist_ok=True)
    lookalike.write_text("short\n", encoding="utf-8")
    assert ceiling.memory_write_error(lookalike, _index_of_size(40_000)) is None


@pytest.mark.live_vault
def test_the_live_index_refuses_growth_and_the_live_user_md_does_not():
    """The reporting copy of both rules, measured on the live vault.

    Marked `live_vault` and so not run by the gate (pytest.ini): a nightly job owns
    these two files, and an assertion pinned to their current bytes would fail the
    next author for the previous writer's change. It re-measures the numbers rather
    than quoting them, so it stays true as the files move — and it skips, rather
    than passes, on the leg that has stopped meaning anything.

    The route half of the message re-measures too, since #3298. It used to demand the
    generic `<slug>` route unconditionally, which is true only while the index has room
    for a line; the same file asserts at :1188 that those spellings must be ABSENT from
    a refusal at room 20, so one of the two had to be wrong and it was this one. The
    contradiction was latent until 2026-10-25, when the nightly wrote the live index to
    20,465 B — 15 B of room, under the 24-byte floor — and it has been red ever since,
    which is why this leg is not simply pinned to today's state: a dream #47 trim under
    20,456 B turns the old leg green again and the two assertions would contradict each
    other unseen until the next fat nightly. The leg now asks the live file how much room
    it has and grades whichever refusal that room selects, through the function a fixture
    test drives in both states — so the branch is covered by the gate-visible suite and
    this node reports which side the vault is on.
    """
    mem = Path.home() / "obsidian" / "lloyd"
    if not (mem / "MEMORY.md").is_file():
        pytest.skip("no vault")
    text = (mem / "MEMORY.md").read_text(encoding="utf-8")
    limit = ceiling.tight_limit("MEMORY.md")
    # Short lines only, so the ONLY rule that can fire is the byte one: an
    # over-long probe line would be refused for the wrong reason and still pass.
    probe = text
    unit = "- [project] filler entry that is comfortably short\n"
    while len(probe.encode()) <= limit:
        probe += unit
    size = len(probe.encode())
    assert size > limit and not ceiling.overlong_index_lines(probe), "probe setup"
    # The room the guard is about to read, read the way the guard reads it: bytes on
    # disk, not the length of the text `read_text` handed back, which loses any CRLF
    # the file has and would quietly move this across the 24-byte floor.
    room = limit - len((mem / "MEMORY.md").read_bytes())
    msg = ceiling.memory_write_error(mem / "MEMORY.md", probe)
    assert msg is not None, f"a {size:,} B MEMORY.md was allowed"
    assert f"{limit:,}" in msg and str(limit) in msg.replace(",", ""), msg
    assert f"{size:,}" in msg, msg
    _assert_index_route_matches_room(msg, room, "live lloyd/MEMORY.md")
    # The file as it stands, written back unchanged, is inside both bounds or the
    # byte rule is the only thing that can refuse it — never the line rule.
    same = ceiling.memory_write_error(mem / "MEMORY.md", text)
    assert same is None or f"{limit:,}" in same, same

    user = (mem / "USER.md").read_text(encoding="utf-8")
    user_bytes = len(user.encode("utf-8"))
    if user_bytes <= ceiling.tight_limit("USER.md"):
        pytest.skip("USER.md is inside its own tight limit: the freeze leg is vacuous")
    if ceiling.memory_ceiling("USER.md") - user_bytes >= 2:
        assert ceiling.memory_write_error(mem / "USER.md", user + "#\n") is None, \
            "the index rules reached USER.md and froze the curator's own file"


# ── the topic-slug cap on the WRITE guard (#2173) ───────────────────────────
# `TOPIC_SLUG_RE`'s 48-character cap sat in two places and neither was the write
# guard: the `file=` JSON-schema pattern on the memory tools, and
# `validate_memory_index.py`, whose own header calls this module "the write guard
# that has to refuse the same two conditions this script reports". `_topic_file_name`
# answered None for a stem outside the grammar, so the guard had no opinion — and
# the two lanes the knowledge-write skill routes a topic file through (`Write`,
# `vault_write`, neither of which passes the `file=` pattern) reached neither place
# that does have one. That is how vault commit `886f2d5b` (2026-10-04) left a
# 52-character topic file (`a-done-closure-over-a-refuted-premise-is-refuted-not.md`)
# standing: the validator's single reported error that night, found only by the
# next day's test run. Every node here runs against the tmp `memories_root`
# fixture, so it grades the guard and not a vault another job owns.

#: The incident's own stem: 52 characters, four over the cap.
INCIDENT_SLUG = "a-done-closure-over-a-refuted-premise-is-refuted-not"


def test_the_slug_cap_the_refusal_names_is_the_cap_the_regex_enforces():
    """One number, not two: the refusal quotes what `TOPIC_SLUG_RE` enforces.

    #1010's rule for ceilings — the number a refusal quotes and the number an
    auditor reports must be one constant — applied to the slug, which until now
    had 48 only as a literal inside the regex.
    """
    assert ceiling.TOPIC_SLUG_MAX_CHARS == 48
    assert ceiling.TOPIC_SLUG_RE.pattern == f"[a-z0-9-]{{1,{ceiling.TOPIC_SLUG_MAX_CHARS}}}"
    assert ceiling.TOPIC_SLUG_RE.fullmatch("a" * 48)
    assert not ceiling.TOPIC_SLUG_RE.fullmatch("a" * 49)
    msg = ceiling.topic_slug_error("a" * 52)
    assert "48-character topic-slug cap" in msg and "52" in msg, msg


@pytest.mark.parametrize("stem", [INCIDENT_SLUG, "a" * 49, "a" * 60])
def test_a_topic_stem_over_the_cap_is_refused_by_the_one_entry_point(memories_root, stem):
    """Clause 1: `memory_write_error` itself refuses it, naming the cap.

    This is the probe from the triage record — the call that returned `None` at
    base. The content is one short line on purpose, far under
    `TOPIC_FILE_CEILING_BYTES`, so the only rule that can fire is the slug one and
    the node cannot pass by catching the byte ceiling by accident.
    """
    _, root = memories_root
    assert len(stem) > ceiling.TOPIC_SLUG_MAX_CHARS, "probe setup"
    target = root / ceiling.TOPICS_SUBDIR / f"{stem}.md"
    msg = ceiling.memory_write_error(target, "- detail\n")
    assert msg is not None, f"a {len(stem)}-character topic slug was accepted"
    assert f"{ceiling.TOPIC_SLUG_MAX_CHARS}-character topic-slug cap" in msg, msg
    assert str(len(stem)) in msg, msg
    assert "topics/" in msg, msg


def test_a_stem_at_the_cap_still_writes_and_an_illegal_one_only_refuses_growth(
        memories_root):
    """The other side of the bound. A guard that refused every write to a file it
    cannot rename would leave the bad name standing forever, because the one lane
    left would be the one it is refusing — so the slug bound sits under the same
    shrink escape `MEMORY.md` gets, and a stem of exactly 48 stays writable.
    """
    _, root = memories_root
    tdir = root / ceiling.TOPICS_SUBDIR
    tdir.mkdir(parents=True, exist_ok=True)
    assert ceiling.memory_write_error(tdir / f"{'a' * 48}.md", "- detail\n") is None, \
        "a slug of exactly the cap is legal and must stay writable"
    assert ceiling.memory_write_error(tdir / "voice-mode.md", "- detail\n") is None

    over = tdir / f"{INCIDENT_SLUG}.md"
    over.write_text("- the detail this file was created to hold, in full\n",
                    encoding="utf-8")
    assert ceiling.memory_write_error(over, "- trimmed\n") is None, \
        "the shrinking repair write must stay possible after a refusal"
    assert ceiling.memory_write_error(over, "- " + "x" * 200 + "\n") is not None, \
        "growing the same file is what has to be refused"


@pytest.mark.parametrize("stem", ["Voice_Mode", "with.dot", "UPPER",
                                  "9" * 48 + "-x"])
def test_a_stem_outside_the_grammar_is_refused_as_the_validator_reports(
        memories_root, stem):
    """The guard now refuses what `validate_memory_index.check` reports for a topic
    file (`slug is not [a-z0-9-]{1,48}`), which is the condition that script's
    header says this guard owns. A short stem outside the grammar is the case
    clause 1's "at or under 48 characters" wording does not reach: it is not a
    length problem, and the refusal says which of the two it is while still naming
    the cap.
    """
    _, root = memories_root
    assert not ceiling.TOPIC_SLUG_RE.fullmatch(stem), "probe setup"
    msg = ceiling.memory_write_error(root / ceiling.TOPICS_SUBDIR / f"{stem}.md",
                                     "- detail\n")
    assert msg is not None, f"{stem}.md was accepted as a topic file"
    assert "48-character topic-slug cap" in msg, msg


def test_a_long_name_outside_the_topics_directory_is_still_nobody_s_business(
        memories_root):
    """The widening must not turn into a naming policy for the whole vault. A
    60-character knowledge note and a lookalike `memory/<long>.md` in a sandbox are
    two shapes a round and a research job write every day; both are writable today
    and both must stay writable, or this is an outage with a test attached.
    """
    _, root = memories_root
    long_note = root.parent / "knowledge" / "ai" / (f"{'a' * 60}.md")
    long_note.parent.mkdir(parents=True, exist_ok=True)
    assert ceiling.memory_write_error(long_note, "# note\n") is None
    lookalike = root.parent / "sandbox" / "memory" / f"{'a' * 60}.md"
    lookalike.parent.mkdir(parents=True, exist_ok=True)
    assert ceiling.memory_write_error(lookalike, "- detail\n") is None
    assert ceiling.memory_write_error(root / "MEMORY.md", "- [project] hook\n") is None


# ── #2212 — a ledger is measured against the file it audits ──────────────────
#
# `test_a_topic_file_is_refused_past_its_ceiling_by_every_writer` above is the
# shared ceiling, and it stays: an ordinary topic is pulled whole by `memory_read`,
# so 32,768 B is a prompt-budget bound and it still applies. A ledger is a different
# kind of file — never read into a prompt, one row per loaded index line — and until
# #2212 it was measured by that same number, which the live arithmetic had already
# outrun: 90 `MEMORY.md` lines x the ledger's own 675 B mean row is ~60,750 B, and
# 32,768 B holds ~48 rows. The audit would have stopped mid-file on a night that did
# nothing wrong. The four nodes below are clauses 1-3 from the caller's side — the
# acceptance probe, the ordinary topic that must not move, and the two halves of the
# shrink pair (a write inside the bound, and the trim the escape exists for); the
# derived number itself, its non-spread, and the prose that must agree with it are in
# `tests/test_memory_ledger_bound.py`.


def test_a_ledger_write_of_40000_bytes_is_allowed_and_one_byte_past_the_bound_names_it(memories_root):
    """Clause 1 of #2212, re-pointed by #3015 at the bound that replaced the first one.
    The probe's shape is unchanged and so is its purpose: before #2212,
    `memory_write_error` answered a 40,000 B prospective `memory-md-ledger` write with
    "over the 32,768-byte topic file ceiling (7,232 B over)", refusing bytes the file
    is entitled to hold.

    After it, the same call answers None, and a write one byte past the derived bound
    refuses naming that bound — 128,000 since #4881 raised the multiple to 5, the bound
    being `LEDGER_MULTIPLIER` x this fixture's 25,600-byte MEMORY.md — while the
    string 32,768 appears nowhere in that message. Naming the wrong bound is the failure
    that would send a curator to split a live ledger, which `LEDGERS` cannot read back;
    over-bound by exactly one byte is where a wrong number does most damage, because it
    is also the size a nightly's next row actually is (#3015's own 937 B of slack was
    four such writes away from being zero).
    """
    _, root = memories_root
    ledger = root / "memory" / "memory-md-ledger.md"
    bound = ceiling.ledger_ceiling("memory-md-ledger")

    assert ceiling.memory_write_error(ledger, "x" * 40_000) is None
    assert bound == 128_000, "the derived bound moved"

    msg = ceiling.memory_write_error(ledger, "x" * (bound + 1))
    assert msg is not None, "a ledger is still bounded, just not at 32,768 B"
    assert "128,000" in msg, msg
    assert "32,768" not in msg, f"a ledger refusal must not quote the shared ceiling: {msg}"
    assert "1 B over" in msg, msg


def test_an_ordinary_topic_stem_is_still_refused_one_byte_past_32768(memories_root):
    """Clause 2, from the side the change must not touch.

    One size, two verdicts, both asserted in the same call sequence: 40,000 bytes is
    legal for `memory-md-ledger` (the node above) and refused for `topics/big`, so
    the derived bound cannot be a ceiling raised for the directory. And the refusal
    keeps its pre-#2212 wording byte for byte, because
    `test_a_topic_file_is_refused_past_its_ceiling_by_every_writer` and
    `scripts/memory/validate_memory_index.py` both quote it.
    """
    _, root = memories_root
    big = root / "memory" / "big.md"

    assert ceiling.memory_write_error(big, "z" * 32_768) is None
    msg = ceiling.memory_write_error(big, "z" * 32_769)
    assert msg is not None and "topic file ceiling" in msg, msg
    assert "32,768-byte topic file ceiling (1 B over)" in msg, msg
    assert ceiling.TOPIC_FILE_CEILING_BYTES == 32_768


def test_a_ledger_write_inside_its_bound_is_accepted_however_full_the_disk_is(memories_root):
    """Clause 3's measuring half — NOT the shrink escape, and the previous version of
    this docstring claimed it was, which the review of round SM_20261006_015104 named:
    a write of `bound - 2_400` bytes (125,600 B under the multiple #4881 raised) sits
    inside the derived bound, so it passes with no escape in the tree at all. The case
    the escape exists for is the node below.

    What this node owns is that the guard still measures an over-bound ledger: 135,600
    bytes on disk, a 125,600 B write accepted, a 135,601 B write refused naming 128,000 —
    so the derived ceiling cannot read as "this file is unbounded now", and the refusal
    cannot name the wrong number. The sizes are the bound's own arithmetic, so the node
    survives a multiplier the way the guard does. The fixture is deliberately an
    already-over-bound ledger: it is the state a real `memory-md-ledger` reaches the
    first night its rows outgrow its bound, and the only state where the two guards can
    be told apart.
    """
    _, root = memories_root
    (root / "memory").mkdir(parents=True, exist_ok=True)
    ledger = root / "memory" / "memory-md-ledger.md"
    bound = ceiling.ledger_ceiling("memory-md-ledger")
    ledger.write_text("x" * (bound + 7_600), encoding="utf-8")

    assert bound == 128_000, "the derived bound moved"
    assert ceiling.memory_write_error(ledger, "x" * (bound - 2_400)) is None
    msg = ceiling.memory_write_error(ledger, "x" * (bound + 7_601))
    assert msg is not None and "128,000" in msg, msg
    assert "32,768" not in msg, f"a ledger refusal must not quote the shared ceiling: {msg}"


def test_an_over_bound_ledger_uses_the_shrink_escape_over_its_own_bound(memories_root):
    """Clause 3, the case the shrink escape (#2173) exists for — untested anywhere for a
    ledger until the review of round SM_20261006_015104 named it.

    The escape is #2173's first check — `size < _on_disk_bytes(path)`, STRICTLY smaller
    than the bytes already on disk, measured before either bound so one rule covers the
    byte ceiling, the tight limit and the name — so a file over its ceiling can always be
    rewritten shorter. For a ledger the only interesting instance of that is a write that
    is BOTH over the derived bound AND shorter than the file: 145,600 B on disk, trimmed
    to 129,600 B — still 1,600 B over its bound, and still the repair the file needs.
    Without the escape that write is refused, and an over-bound ledger could only ever be
    repaired by a rewrite that lands under the bound in a single cut: the freeze #2173
    exists to prevent, moved from the shared ceiling onto the derived one.

    Four calls say where the rule stops. 129,600 and 135,600 both accepted — every strictly
    smaller write is, so a curator may trim in stages and stop above the bound without the
    guard blocking the next cut. 145,600, equal to the bytes on disk and therefore not
    smaller than them, refused naming 128,000 and not 32,768: the escape ends at strictly
    smaller, and a same-size rewrite keeps the overrun exactly as over as it was. 145,601
    refused the same way — a growth is measured against the derived bound, which is also
    the half proving the two acceptances above were the escape firing and not a guard that
    stopped measuring.
    """
    _, root = memories_root
    (root / "memory").mkdir(parents=True, exist_ok=True)
    ledger = root / "memory" / "memory-md-ledger.md"
    bound = ceiling.ledger_ceiling("memory-md-ledger")
    disk = bound + 17_600
    ledger.write_text("x" * disk, encoding="utf-8")

    assert bound == 128_000, "the derived bound moved, and the sizing below with it"
    trim = bound + 1_600
    assert trim > bound, (
        f"the write under test must be OVER the bound ({bound}) or this node is the one "
        "above again, which is the finding it was written to answer")
    for smaller in (trim, bound + 7_600):
        assert ceiling.memory_write_error(ledger, "x" * smaller) is None, (
            f"the shrink escape did not fire for a {smaller} B write into a {disk} B "
            "ledger: an over-bound ledger can now only be repaired by a write that lands "
            "under the bound in one go")

    for not_smaller in (disk, disk + 1):
        msg = ceiling.memory_write_error(ledger, "x" * not_smaller)
        assert msg is not None and "128,000" in msg, (not_smaller, msg)
        assert "32,768" not in msg, (
            f"a ledger refusal must not quote the shared ceiling: {msg}")


def test_the_raised_multiplier_moves_the_ledger_bound_and_not_the_audited_file_ceiling():
    """#4881 clause 1: the knob is the multiplier, and the multiplier only.

    Measured for this round, `scripts/memory/memory_ledger.py status` printed
    `memory-md-ledger: 100939 B against its former bound, headroom 1461, 112 rows, RETIRE ROWS`
    with `without a row: 0` — the audit complete while the prospective whole-file guard
    refused ordinary rows. `memory_ledger.py retire --dry-run` archived 0 rows
    (`MEMORY.md: 0 row(s) would archive, 112 kept (line still loaded)`), which is #1996's
    design: the only shrink route is exhausted by construction, so the bound was the thing
    to move, not the content. The multiple goes 4 -> 5 and the bound answers 128,000.

    What must NOT move with it is the audited file's own budget, because that is the
    prompt byte bill: `memory_ceiling('MEMORY.md')` stays 25,600 and its tight limit
    stays 20,480 (MEMORY.md measured 20,448 B at filing — 32 B of slack, which #2212's
    ruling says is the point rather than an accident). A round that relieved the ledger by
    raising MEMORY.md's ceiling would pay for a bookkeeping file in every turn's prompt;
    the last two asserts are what makes that impossible to do quietly.
    """
    assert ceiling.LEDGER_MULTIPLIER == 5, (
        "#4881 raised the multiple 4 -> 5; a sixth needs its own ruling, not an edit here")
    assert ceiling.ledger_ceiling("memory-md-ledger") == 128_000
    assert ps.memory_ceiling("MEMORY.md") == 25_600, (
        "the ledger's bound moved; the audited file's ceiling is the prompt bill and "
        "#2212 fixed it on purpose")
    assert ceiling.tight_limit("MEMORY.md") == 20_480, (
        f"the index tight budget is the other half of that ruling: {ceiling.tight_limit('MEMORY.md')}")


def test_the_room_the_raise_buys_admits_a_real_row_and_one_byte_past_it_still_refuses():
    """#4881 clause 2: the wall that refused every row write is gone; the bound is not.

    `topic_size_error` measures the PROSPECTIVE whole file, not the delta. Measured for
    this round, the live 100,939 B ledger had 1,461 B against its former bound; adding one
    1,086 B history-bearing row would have crossed it. Both writers the nightly needs —
    §2's <=10 backfill rows and its `checked:` re-stamps — therefore had to pass after the
    raise rather than merely fit a smaller mean row.

    27,061 B of new room admits that write and refuses the byte past the new bound, and
    the refusal keeps every word that made the old one actionable: it names 128,000,
    spells the derivation as `5 x MEMORY.md's 25,600-byte ceiling`, counts the overrun, and
    still says DO NOT SPLIT — because a second ledger file is a worse failure than the
    refusal (`status` cannot see a row in a file it does not read, #2838's second failure).
    The retired bound appearing anywhere in the message would mean two still enforce.

    Called on text only: no file is written, no vault is touched — the same predicate
    `memory_add` consults before it commits.
    """
    live_bytes, row = 100_939, 1_086      # measured live size + a history-bearing row
    bound = ceiling.ledger_ceiling("memory-md-ledger")
    assert bound == 128_000, bound

    assert ceiling.topic_size_error("topics/memory-md-ledger", "x" * (live_bytes + row)) is None, (
        f"a ledger at its filing size plus one real row must be writable again; the room "
        f"the raise bought is {bound - live_bytes} B")

    msg = ceiling.topic_size_error("topics/memory-md-ledger", "x" * (bound + 1))
    assert msg is not None, "the bound did not move, it vanished"
    assert "128,000" in msg and "5 x MEMORY.md's 25,600-byte ceiling" in msg, msg
    assert "1 B over" in msg, msg
    assert "Do not split a live ledger" in msg, msg
    # The character-class spelling is the file's own idiom for this exact problem
    # (`test_memory_ledger_bound.py`'s `RETIRED_LEDGER_CAPS`): the refusal of a figure
    # must not itself contain that figure, or the grep that finds a retired bound finds
    # this line too and the ban cannot be stated.
    assert not re.search(r"102[,_ ]?400", msg), (
        f"a retired bound is still being quoted: {msg}")


# ── #2838: a no-room index refusal must not order an index line ───────────────
#
# `index_file_refusal` tells a writer to write a topic file AND to "give the index ONE typed
# line … ending `→ topics/<slug>`". That second half is advice only while a line fits, and the
# tight limit is the bound that stops one fitting: at the size the index actually fails at —
# 20,463 B on disk against the 20,480 B limit, the figure #2649's autotriage record quotes —
# the shortest legal typed line (24 B) is refused, so the refusal ordered the edit it refuses
# next. A writer that complied anyway left a detail file the index never linked: #2613, #2649.
#
# `index_no_room_error` answers that case. Its predicate is the index's room ON DISK, which is
# why every fixture below writes the file before asking — `_on_disk_bytes` measures there and
# refuses to be handed a number (`app/memory_ceiling.py:248-259`). `TOPIC_LINE_MIN_BYTES` is
# 24, so `room=20` is four bytes short of the cheapest line the old sentence could order, and
# `room=512` is the room the tight-limit fixture above leaves.

def _index_linking(target: str, room: int, limit: int) -> str:
    """Index text of exactly `limit - room` bytes, every bullet of it linking `target`.

    The slack is absorbed by a `#` heading line — neither a bullet nor an index line, so it
    cannot trip the 300-character cap the same guard enforces — which lets the fixture be
    sized to the byte. The assert is part of the helper: on this path the room IS the branch.
    """
    line = f"- [project] filler entry that is comfortably short → {target}\n"
    size = limit - room
    text = INDEX_HEAD
    while len(text.encode("utf-8")) + len(line.encode("utf-8")) <= size - 2:
        text += line
    rem = size - len(text.encode("utf-8"))
    assert rem >= 2, f"no room left for a padding line at size {size}"
    text += "#" * (rem - 1) + "\n"
    assert len(text.encode("utf-8")) == size, (
        f"fixture is {len(text.encode())} B, not {size}: the room is the branch")
    return text


def _grow_by(text: str, extra: int) -> str:
    """`text` plus exactly `extra` more bytes, as a heading line no rule reads."""
    assert extra >= 2
    return text + "#" * (extra - 1) + "\n"


def _assert_index_route_matches_room(msg: str, room: int, where: str) -> None:
    """What route text a refusal must carry, decided by the index's room. One place.

    This file held two assertions that contradict each other until #3298: the live node
    demanded `lloyd/memory/<slug>.md` and `topics/<slug>` of a live `lloyd/MEMORY.md`
    at 20,465 B against its 20,480 B tight limit — 15 B of room, nine under the 24-byte
    `TOPIC_LINE_MIN_BYTES` — while `test_a_no_room_index_refusal_orders_no_index_line`
    (:1188) demanded those same two strings be ABSENT from a refusal at room 20 (#2838,
    `bb99f4e0`). The message is right in both cases and the older assertion was wrong
    about which refusal the live state selects: below the floor `index_no_room_error`
    answers, and stopping the writer being told to "give the index ONE typed line …
    ending `→ topics/<slug>`" is the entire reason that branch exists — an index line
    costs 24 B and the guard has just measured fewer than that. The placeholders are
    advice again only in `index_tight_limit_error`, the roomy branch that can honour
    them. Room picks the text; `where` says which room this call read, because the same
    assert off the live vault and off a fixture is a different claim about the world.
    """
    if room >= ceiling.TOPIC_LINE_MIN_BYTES:
        assert "lloyd/memory/<slug>.md" in msg and "topics/<slug>" in msg, (
            f"{where}: with {room} B free — at least the "
            f"{ceiling.TOPIC_LINE_MIN_BYTES} B the shortest legal index line costs — the "
            "refusal must carry the generic add-a-line route, since that is the route "
            f"an agent can actually follow there: {msg}")
    else:
        assert "consolidation owed" in msg, (
            f"{where}: with {room} B free the refusal must send the writer to "
            f"dream-consolidation (#47), the only action that reopens room: {msg}")
        for placeholder in ("lloyd/memory/<slug>.md", "topics/<slug>"):
            assert placeholder not in msg, (
                f"{where}: {placeholder!r} appears in a refusal whose index has {room} B "
                "free — that is the instruction #2838 removed, ordering an edit the same "
                f"guard then refuses: {msg}")


def _chain_before_2838(path, prospective: str):
    """`memory_write_error` exactly as it read before #2838, for verdict parity.

    Re-typed from the shipped helpers rather than loaded out of git so the comparison uses the
    same live constants the new chain does — a change to a bound moves both sides together. The
    shrink escape is read through `_on_disk_bytes` like the real one, not through
    `read_bytes`, so a missing file answers 0 here too.
    """
    filename = Path(path).name
    topic = ceiling.topic_slug(filename)
    if topic is not None:
        return ceiling.topic_size_error(filename, prospective)
    bound = ps.memory_ceiling(filename) or 0
    size = len(prospective.encode("utf-8"))
    if size < ceiling._on_disk_bytes(Path(path)):
        return None
    if size > bound:
        return ps.size_error(filename, prospective)
    if filename == "MEMORY.md":
        return (ceiling.index_line_length_error(filename, prospective)
                or ceiling.index_tight_limit_error(filename, prospective))
    return None


def test_a_no_room_index_refusal_orders_no_index_line(memories_root):
    """Clause 1: at 20 B of room the refusal stops telling the writer to add a line.

    The index sits 20 B under `tight_limit('MEMORY.md')` on disk and the write adds an entry, so
    the prospective file is over the limit and the verdict is the refusal
    `index_tight_limit_error` returns today — only the text changes. Three phrases are pinned
    out: the order itself ("ONE typed line"), the placeholder it targets ("topics/<slug>"), and
    "give the index", the clause that sentence introduces itself with. The third is what keeps a
    re-word honest: a message that dropped the byte count but kept that clause would still order
    an edit the same guard refuses on the next call.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    index = _index_linking("topics/a-topic", room=20, limit=limit)
    (root / "MEMORY.md").write_text(index, encoding="utf-8")

    msg = ceiling.memory_write_error(root / "MEMORY.md",
                                     index + "- [project] a new finding → topics/new-rule\n")

    assert msg is not None, "the write must stay refused — this clause is about text only"
    assert "ONE typed line" not in msg, msg
    assert "topics/<slug>" not in msg, msg
    assert "give the index" not in msg, msg
    assert "consolidation owed" in msg, msg


def test_the_no_room_refusal_names_a_linked_topic_and_the_tight_limit(memories_root):
    """Clause 2: the route it gives names a linked topic, its room, and the byte bound.

    The fixture's topic sits at about half `topic_ceiling` — the live counterpart,
    `lloyd/memory/operational-corrections-anti-patterns.md`, measured 19,069 B of 32,768 B on
    2026-10-16 — and the index links it, so the merge the refusal proposes is a write this same
    guard admits, which the last assertion checks instead of assuming. Four facts have to be
    printed for a writer to act without guessing: the linked name as the index spells it, the
    bytes free of it, the ceiling those bytes are free under, and the tight limit as the reason
    no line can be added — with its thousands separator, the form every other byte count in
    this module's refusals uses and the one a nightly greps.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    topic = root / "memory" / "a-topic.md"
    topic.parent.mkdir(exist_ok=True)
    topic.write_text("# A topic\n\n" + "detail. " * 2000, encoding="utf-8")   # ~16 KB of 32,768
    index = _index_linking("topics/a-topic", room=20, limit=limit)
    (root / "MEMORY.md").write_text(index, encoding="utf-8")

    msg = ceiling.memory_write_error(root / "MEMORY.md",
                                     index + "- [project] a new finding → topics/new-rule\n")

    assert "topics/a-topic" in msg, msg
    assert f"{limit:,}" in msg, f"the tight limit has to be the stated reason: {msg}"
    assert "20 of those bytes are free" in msg, msg
    bound = ceiling.topic_ceiling("topics/a-topic")
    assert f"{bound - len(topic.read_bytes()):,}" in msg and f"{bound:,}" in msg, msg
    assert "No new index line can be added" in msg, msg
    assert "dream-consolidation" in msg, (
        "the run that reopens the room has to be named: " + msg)
    assert "consolidation owed" in msg, msg
    assert ceiling.topic_size_error("topics/a-topic", topic.read_text() + "x" * 2000) is None, (
        "the refusal offered a target its own topic ceiling would refuse")


def test_the_no_room_refusal_invents_no_target_when_no_linked_topic_has_room(memories_root):
    """Clause 2's negative: no linked topic with room means no name, and still the record.

    The one topic this index links is 100 B under its ceiling, below the
    `MIN_TOPIC_MERGE_BYTES` the module documents — the guard cannot know the length of a detail
    it has not been handed, so it must not offer a file that may not hold it. Naming
    `topics/nearly-full` anyway would have the writer's next call refused by the topic ceiling,
    which is how an orphan is made: an instruction the same guard rejects.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    bound = ceiling.topic_ceiling("topics/nearly-full")
    (root / "memory").mkdir(exist_ok=True)
    (root / "memory" / "nearly-full.md").write_text(
        "# Nearly full\n\n" + "x" * (bound - 100), encoding="utf-8")
    index = _index_linking("topics/nearly-full", room=20, limit=limit)
    (root / "MEMORY.md").write_text(index, encoding="utf-8")

    msg = ceiling.memory_write_error(root / "MEMORY.md",
                                     index + "- [project] a new finding → topics/new-rule\n")

    assert "topics/nearly-full" not in msg, msg
    assert "ONE typed line" not in msg, msg
    assert "cannot be created" in msg, msg
    assert "consolidation owed" in msg, msg


def test_an_index_with_a_lines_worth_of_room_keeps_the_add_a_line_route(memories_root):
    """Clause 3: with room for a line the refusal keeps its present text, byte for byte.

    Two rooms are sampled because the branch is a comparison against a floor and not a flag. At
    `limit - 512`, the room the pre-existing test above leaves, and at `limit - 24` =
    `TOPIC_LINE_MIN_BYTES` exactly, the write is over the tight limit and both must still read
    "give the index ONE typed line": at 24 B of room a line of the floor size lands the file ON
    the limit, which `index_tight_limit_error` does not refuse (`>` not `>=`). Neither case is
    one to re-text, and the second is exactly where a branch written as "the tight refusal
    fired" rather than "no line fits" would have gone wrong. The final assertion keeps the
    branch itself out of the entry point: `memory_write_error` grew no message of its own, so
    its verdicts stay the ones its docstring describes.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    two_lines = ("- [project] an entry with something worth recording here → topics/a-topic\n"
                 "- [project] and a second entry the same write must also carry → topics/x\n")
    assert len(two_lines.encode("utf-8")) > ceiling.TOPIC_LINE_MIN_BYTES

    for room in (512, ceiling.TOPIC_LINE_MIN_BYTES):
        index = _index_linking("topics/a-topic", room=room, limit=limit)
        (root / "MEMORY.md").write_text(index, encoding="utf-8")
        extra = 665 if room == 512 else len(two_lines.encode("utf-8"))
        prospective = index + two_lines if room != 512 else _grow_by(index, extra)
        assert len(prospective.encode("utf-8")) > limit, "fixture must be a growing write"

        msg = ceiling.memory_write_error(root / "MEMORY.md", prospective)

        assert msg is not None, f"room {room}: the write must still be refused"
        assert f"over the {limit:,}-byte tight limit" in msg, msg
        assert "ONE typed line" in msg and "topics/<slug>" in msg, msg
        assert "This is stop-and-write-a-topic-file" in msg, msg

    # The entry point grew no message of its own. Its docstring is the one long string that
    # belongs in `co_consts`, so it is excluded by identity rather than by length — a length
    # filter alone would trip on the docstring and read as a verdict change.
    entry_consts = [c for c in ceiling.memory_write_error.__code__.co_consts
                    if isinstance(c, str) and c is not ceiling.memory_write_error.__doc__]
    assert not [c for c in entry_consts if len(c) > 40], (
        "a refusal message appeared in the entry point instead of in the callee it delegates "
        f"to: {[c for c in entry_consts if len(c) > 40]}")


def test_the_route_a_refusal_carries_is_decided_by_the_room_the_index_has(memories_root):
    """#3298 clause 2: both sides of the route leg, graded with no vault read.

    `_assert_index_route_matches_room` is what the live node now reads, and the gate
    deselects `live_vault` — so a helper reached only from that node would have each of
    its branches checked once a night, by whichever branch the nightly job happens to
    leave the index in. This drives both from fixtures instead: room 20, the no-room
    state the live index has been in since the 2026-10-25 nightly wrote it to 20,465 B of
    its 20,480 B limit, and room `TOPIC_LINE_MIN_BYTES` exactly, the floor where a
    24-byte line lands the file ON the limit and adding a line is still honest advice.

    Two things keep the driver honest rather than decorative. The room each message is
    graded against is re-read from the file the fixture wrote, not taken from the loop
    argument, so a fixture that failed to land the intended size cannot pass on the
    branch its argument names. And the final block compares the two refusals against
    each other: the placeholders must be absent from the no-room one and present in the
    floor one, which is the only assertion here that fails if the guard ever learns to
    answer both rooms with a single text — a case in which the helper would otherwise
    grade one message twice and call it two branches.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    topic = root / "memory" / "a-topic.md"
    topic.parent.mkdir(exist_ok=True)
    topic.write_text("# A topic\n\n" + "detail. " * 2000, encoding="utf-8")   # ~16 KB of 32,768
    two_lines = ("- [project] an entry with something worth recording here → topics/a-topic\n"
                 "- [project] and a second entry the same write must also carry → topics/x\n")

    msgs = {}
    for room, label in ((20, "below the floor"),
                        (ceiling.TOPIC_LINE_MIN_BYTES, "at the floor")):
        index = _index_linking("topics/a-topic", room=room, limit=limit)
        (root / "MEMORY.md").write_text(index, encoding="utf-8")
        prospective = index + two_lines
        assert len(prospective.encode("utf-8")) > limit, "the write must be a growing one"

        msg = ceiling.memory_write_error(root / "MEMORY.md", prospective)
        assert msg is not None, f"{label}: the write must stay refused"
        assert f"over the {limit:,}-byte tight limit" in msg, msg

        room_read = limit - len((root / "MEMORY.md").read_bytes())
        assert room_read == room, (
            f"{label}: the guard saw {room_read} B of room, not the {room} the fixture "
            "asked for, so it did not produce the refusal this case is about")
        _assert_index_route_matches_room(msg, room_read, f"fixture {label}")
        msgs[room] = msg

    for placeholder in ("lloyd/memory/<slug>.md", "topics/<slug>"):
        assert placeholder not in msgs[20] and placeholder in msgs[ceiling.TOPIC_LINE_MIN_BYTES], (
            f"{placeholder!r} is not the pair's discriminator any more — both branches "
            f"below and at the floor read alike, so the helper above is grading one "
            f"message twice: {msgs[20]!r}")


def test_the_no_room_branch_moves_no_verdict(memories_root):
    """Clause 4: the new branch answers where the old chain already refused, never wider.

    The chain this module ran before #2838 is re-typed as `_chain_before_2838` and sampled
    against it over prospective sizes covering every path the entry point can take: a shrinking
    file, a line that fits the room, one landing exactly on the limit, one a byte over, one past
    the ceiling, a long line in a roomy index, a long line in a NO-ROOM index, and the no-room
    new-entry case. Verdict parity is asserted in both directions because the half that matters
    here is "nothing that passed now fails" — a new refusal is a new way to lose a finding — and
    the text is asserted identical everywhere except the one case the clause is about. The long
    line over a no-room index is the ordering proof: the line-cap refusal is still first, so
    `index_no_room_error` sits between the two and not above them. The shrink escape is sampled
    at the no-room size on purpose, since that is the state where losing it would strand the
    file over its limit with no way back. Two cases are the documented exceptions, listed and
    checked rather than skipped below, because #3562 added a refusal on purpose and this node
    is where a sweep that silently stops noticing it would be caught.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    roomy = _index_linking("topics/a-topic", room=512, limit=limit)
    tight = _index_linking("topics/a-topic", room=20, limit=limit)
    long_line = f"- [project] {'k' * 400} → topics/a-topic\n"
    assert len(long_line) - 1 > ceiling.INDEX_LINE_MAX_CHARS

    cases = {
        "shrinking an over-tight file": (tight, tight[:2000]),
        "a line that fits the room": (roomy, roomy + "- [project] fits → topics/a-topic\n"),
        "exactly on the limit": (roomy, _grow_by(roomy, limit - len(roomy.encode("utf-8")))),
        "one byte over": (roomy, _grow_by(roomy, limit - len(roomy.encode("utf-8")) + 1)),
        "past the ceiling": (roomy, _grow_by(roomy, 6000)),
        "a long line, room on disk": (roomy, roomy + long_line),
        "a long line, no room on disk": (tight, tight + long_line),
        "no room, a new entry": (tight, tight + "- [project] new → topics/new-rule\n"),
    }
    # Nothing below samples a refusal of a fixture that is itself illegal: if the filler
    # bullets carried an over-long line, the text compared against the old chain would be
    # `index_line_length_error`'s for a reason unrelated to the line each case appends, and
    # the comparison would pass while testing the wrong branch.
    assert ceiling.overlong_index_lines(tight) == [], (
        f"the fixture holds {len(ceiling.overlong_index_lines(tight))} over-long line(s)")
    assert ceiling.overlong_index_lines(roomy) == [], (
        f"the fixture holds {len(ceiling.overlong_index_lines(roomy))} over-long line(s)")
    assert [len(ln) for ln in ceiling.overlong_index_lines(tight + long_line)] == [
        len(long_line) - 1], "exactly one line is over the cap: the line the case appended"

    # #3562 moved exactly two verdicts in this sweep, and both are named rather than waived:
    # an index that sits 512 B under the limit and a write that would put a file exactly ON
    # it. Both leave less room than the reserve, which is the state the item exists to
    # refuse — 512 B could not carry the ~250 B hook line run 47 needed twice. Every other
    # case here is out of the band (negative room, or the line-cap term answering first), so
    # parity with the pre-#2838 chain still grades the branch this node is about.
    reserve_moved = {"a line that fits the room", "exactly on the limit"}

    for label, (on_disk, prospective) in cases.items():
        (root / "MEMORY.md").write_text(on_disk, encoding="utf-8")
        got = ceiling.memory_write_error(root / "MEMORY.md", prospective)
        want = _chain_before_2838(root / "MEMORY.md", prospective)
        if label in reserve_moved:
            room = limit - len(prospective.encode("utf-8"))
            assert 0 <= room < ceiling.INDEX_ROOM_RESERVE_BYTES, (
                f"{label}: the fixture left {room} B, outside the band #3562 refuses, so the "
                "exception below is no longer the reason the verdict differs")
            assert want is None and got is not None, (
                f"{label}: #3562 was expected to refuse where #2838's chain allowed, got "
                f"{want!r} / {got!r}")
            assert f"{ceiling.INDEX_ROOM_RESERVE_BYTES:,}" in got and f"{room:,}" in got, (
                f"{label}: the refusal that moved this verdict is not the room reserve's: "
                f"{got}")
            continue
        assert (got is None) == (want is None), (
            f"{label}: the new branch moved a verdict — now "
            f"{'refused' if got else 'allowed'}, before #2838 "
            f"{'refused' if want else 'allowed'}")
        if label == "no room, a new entry":
            # The one case the clause is about: refused before, refused after, and the TEXT
            # is the only thing that differs — asserted as different, not skipped.
            assert got != want and got is not None and want is not None, (
                "the no-room case is the whole change: its verdict must be unchanged and "
                "its text must not be")
            assert "ONE typed line" in want and "ONE typed line" not in got, (
                "the old text ordered a line, the new one must not")
        else:
            assert got == want, f"{label}: text moved on a case the clause does not cover"

    # The case the first gate read reasoned about rather than ran: a long line over an index
    # with no room. `index_line_length_error` was the FIRST term of the old chain, so it was
    # already the answer there — the new term is second in the chain and never reached, which
    # is what makes the equality below possible at all. A write cannot be "newly refused" by a
    # term that is never consulted on it.
    long_prospective = tight + long_line
    (root / "MEMORY.md").write_text(tight, encoding="utf-8")
    got_long = ceiling.memory_write_error(root / "MEMORY.md", long_prospective)
    assert got_long == _chain_before_2838(root / "MEMORY.md", long_prospective) == (
        ceiling.index_line_length_error("MEMORY.md", long_prospective)), (
        "the long-line refusal over a no-room index is not the term that answered before "
        "#2838 either")
    # Called on its own the new term does answer this text — it knows only the tight limit,
    # not the chain's priority. What keeps it off a long-line write is the chain: the first
    # term refuses and `or` short-circuits, which is the equality above. So the term is
    # reachable only for texts that hold no over-long line.
    assert ceiling.index_no_room_error(root / "MEMORY.md", "MEMORY.md",
                                       long_prospective) is not None

    (root / "MEMORY.md").write_text(tight, encoding="utf-8")
    assert ceiling.memory_write_error(root / "MEMORY.md", tight[:2000]) is None, (
        "the shrink escape at `memory_ceiling.py:333-337` stopped admitting a shrinking "
        "over-limit index")
    no_room = ceiling.memory_write_error(root / "MEMORY.md",
                                         tight + "- [project] new → topics/new-rule\n")
    assert "consolidation owed" in no_room, no_room
    assert "consolidation owed" in ceiling.index_tight_limit_error(
        "MEMORY.md", _grow_by(roomy, limit - len(roomy.encode("utf-8")) + 1)), (
        "the record the new branch copies has gone out of the refusal it re-texts")
    # `index_line_length_error` is the OTHER index refusal, and clause 4 asks that its text
    # be untouched. It has never carried the owed record — the record belongs to the
    # tight-limit pair — so it is pinned byte-for-byte against the shipped builder instead
    # of being asserted to contain a sentence that was never in it.
    (root / "MEMORY.md").write_text(roomy, encoding="utf-8")
    assert ceiling.memory_write_error(root / "MEMORY.md", roomy + long_line) == (
        ceiling.index_line_length_error("MEMORY.md", roomy + long_line)), (
        "the long-line refusal no longer answers as its own builder does")
    # The long-line refusal's own route, quoted as it is shipped: shortening the line IS an
    # addable edit, which is why clause 4 leaves this text alone. It says "keep one typed
    # line", not the tight refusal's "give the index ONE typed line" — the two sentences are
    # different advice and this assertion is where that difference is pinned.
    assert "keep one typed line" in ceiling.index_line_length_error("MEMORY.md", long_line)


def test_the_no_room_term_only_ever_narrows_the_tight_refusal(memories_root):
    """Clause 4 as a property, not a sample: the new term refines the tight refusal.

    Every text below is asked of both builders over the same file on disk, and the claim is
    one-directional: where `index_no_room_error` answers, `index_tight_limit_error` must
    already have been answering. That implication is why no write can become newly refused —
    the entry point's chain only ever reaches the new term on a text the old chain rejected,
    and the text it returns is a re-wording, so a pass can only lose the old advice, never
    add a refusal. The direction matters and is asserted as such: the converse fails by
    design, since a roomy index is over the limit on the PROSPECTIVE size and keeps the
    add-a-line route.

    The last three rows are the term's other exits: a non-index memory file has no tight
    limit to be out of room under, a topic file is measured by a different bound, and a file
    that does not exist yet has the whole limit free.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    roomy = _index_linking("topics/a-topic", room=512, limit=limit)
    tight = _index_linking("topics/a-topic", room=20, limit=limit)
    (root / "MEMORY.md").write_text(tight, encoding="utf-8")

    texts = {
        "empty file": "",
        "well under the limit": tight[:2000],
        "roomy index, one line more": roomy + "- [project] fits → topics/a-topic\n",
        "roomy index, past the limit": _grow_by(roomy, 665),
        "no-room index, one line more": tight + "- [project] new → topics/new-rule\n",
        "no-room index, a long line": tight + f"- [project] {'k' * 400} → topics/a-topic\n",
        "past the ceiling": _grow_by(roomy, 6000),
    }
    for label, text in texts.items():
        narrowed = ceiling.index_no_room_error(root / "MEMORY.md", "MEMORY.md", text)
        tight_refusal = ceiling.index_tight_limit_error("MEMORY.md", text)
        assert narrowed is None or tight_refusal is not None, (
            f"{label}: the no-room term refused a text the tight limit allowed, which is a "
            "new refusal and the one thing this clause forbids")

    assert ceiling.index_no_room_error(root / "USER.md", "USER.md", "x" * 40_000) is None, (
        "USER.md has no tight limit, so it has no no-room case")
    assert ceiling.index_no_room_error(root / "memory" / "a-topic.md",
                                      "topics/a-topic.md", "x" * 40_000) is None
    assert ceiling.index_no_room_error(root / "no-such-file.md", "MEMORY.md",
                                       tight + "- [project] new → topics/new-rule\n") is None, (
        "a file that does not exist yet has the whole tight limit free to grow into")


def test_the_three_audit_citations_still_land_on_their_symbols():
    """Clause 5: the lines `lloyd/reviews/2026-09-14-user-md-audit.md` cites by number.

    `tests/test_prompt_surface_budget.py` reads that note from the vault and resolves 114, 162
    and 262 against this file; this node is the copy that fails inside the suite this round
    changes, and it pins symbols rather than prose — 114 binds `MEMORY_TIGHTNESS`, 162 the
    `tight_limit` def, 262 the `memory_write_error` def. The last assertion is why #2838's
    section was appended at the bottom of the module instead of sitting beside the refusal it
    re-texts: anything inserted above line 262 moves a cited line, which is the hazard the
    citation block inside `memory_write_error` warns about.
    """
    src = (Path(__file__).resolve().parents[1] / "app" / "memory_ceiling.py").read_text()
    lines = src.split("\n")

    assert lines[114 - 1] == "MEMORY_TIGHTNESS = 0.80", lines[114 - 1]
    assert lines[162 - 1].startswith("def tight_limit("), lines[162 - 1]
    assert lines[262 - 1].startswith("def memory_write_error("), lines[262 - 1]
    assert src.index("def index_no_room_error(") > src.index("def memory_write_error("), (
        "the #2838 section moved above a cited line")


def test_the_line_floor_is_the_line_the_add_a_line_route_orders():
    """The 24-byte floor is the cheapest line the sentence it replaces could order.

    `TOPIC_LINE_MIN_BYTES` derives from the shortest entry type and the shortest legal slug, so
    it is pinned against both grammars that define them: `TYPED_ENTRY_RE` must match the line,
    `TOPIC_LINK_RE` must find its pointer, and `topic_slug` must accept its one-character slug.
    A widened `ENTRY_TYPES` or a changed pointer would otherwise move the constant while the
    branch went on comparing against a line no writer can produce. And `20 < 24` is the number
    clause 1's fixture is built on, so the comparison that makes it no-room is asserted too.
    """
    shortest = "- [user] x → topics/a\n"

    assert ceiling.SHORTEST_TOPIC_LINE == shortest
    assert ceiling.TOPIC_LINE_MIN_BYTES == len(shortest.encode("utf-8")) == 24
    assert ps.TYPED_ENTRY_RE.match(shortest), shortest
    assert ceiling.TOPIC_LINK_RE.search(shortest), shortest
    assert ceiling.topic_slug("topics/a") == "a"
    assert ceiling.linked_topic_files(shortest) == ["topics/a"]
    assert 20 < ceiling.TOPIC_LINE_MIN_BYTES


# ── #3562: the room a write may leave under the tight limit ──────────────────
#
# Run 47's own record (`~/lloyd-data/autonomy-runs/47/run_47_20261029_180839.md`) names the
# generator of a never-indexed topic file: the curation pass before it (#3542, vault
# `e9af9933`) tightened `lloyd/MEMORY.md` to leave *exactly* 225 B under the tight limit, and
# the nightly then wrote two topic files needing ~250 B each of hook line — under 225 B, so it
# shipped them unhooked. Every bound this module had was a *ceiling*: a write that fits is
# admitted however little room it leaves, and room is precisely what the next writer spends.
#
# `INDEX_ROOM_RESERVE_BYTES` is the floor under that room, and `index_room_reserve_error` is
# the predicate. It runs BEFORE the shrink escape (`app/memory_ceiling.py:333`), which is the
# whole reason it exists: a tightening pass is by definition a shrink, so a rule placed under
# that escape measures only growing writes and leaves the generator untouched. Every fixture
# below therefore states the room by the bytes it writes, because `_on_disk_bytes` reads the
# file and refuses to be handed a number.

def _reserve_probe(root: Path, on_disk_room: int, prospective_room: int) -> str | None:
    """Ask the guard about an index sitting at `on_disk_room`, written to `prospective_room`.

    Both rooms are `tight_limit('MEMORY.md') - bytes`, which is the quantity the reserve
    guards, and `_index_linking` sizes the file to the byte. A negative room is an
    over-the-limit state, which is how the sub-floor and over-limit refusals are reached.
    """
    limit = ceiling.tight_limit("MEMORY.md")
    (root / "MEMORY.md").write_text(
        _index_linking("topics/a-topic", room=on_disk_room, limit=limit), encoding="utf-8")
    return ceiling.memory_write_error(
        root / "MEMORY.md",
        _index_linking("topics/a-topic", room=prospective_room, limit=limit))


def test_the_room_reserve_is_two_of_the_widest_lines_the_index_grammar_allows():
    """Clause 1's first half: the reserve is derived, and from this module's own constants.

    Two lines is the unit the orphan is measured in — the nightly writes a topic file and
    needs one hook line per file, and two of them is what run 47 needed room for — and the
    widest line the grammar allows is `INDEX_LINE_MAX_CHARS` characters plus the newline that
    ends it, so a reserve of `2 * (INDEX_LINE_MAX_CHARS + 1)` is two of those and no less.
    The definition is read out of the source as well as evaluated, because the clause says
    *derived*: a future edit that types `602` in place of the expression keeps the number
    today and severs it from the cap tomorrow, which is the drift #1895 removed from the
    tight limit and #3143 from the skip rail.
    """
    # No byte figure on this line: the point of the node is that the reserve is the
    # expression and nothing else, and a literal here is the drift #1895 removed from the
    # tight limit — a cap change would redden this node instead of moving both sides.
    assert ceiling.INDEX_ROOM_RESERVE_BYTES == 2 * (ceiling.INDEX_LINE_MAX_CHARS + 1)
    src = (ROOT / "app" / "memory_ceiling.py").read_text(encoding="utf-8")
    defined = re.search(r"^INDEX_ROOM_RESERVE_BYTES\s*=\s*(.+)$", src, re.M)
    assert defined is not None, "the reserve is not a module-level constant"
    assert "INDEX_LINE_MAX_CHARS" in defined.group(1), (
        f"the reserve is assigned {defined.group(1)!r}, which does not read the line cap it "
        "is two of — the figure would then be a literal wearing a name")
    widest = "- [project] " + "a" * (ceiling.INDEX_LINE_MAX_CHARS - len("- [project] "))
    assert len(widest) == ceiling.INDEX_LINE_MAX_CHARS, "fixture is a maximal index line"
    assert ceiling.INDEX_ROOM_RESERVE_BYTES >= 2 * len(widest.encode("utf-8")), (
        "two maximal lines do not fit in the room the reserve claims to hold")
    assert ceiling.INDEX_ROOM_RESERVE_BYTES > 2 * 250, (
        "run 47's two hook lines cost ~250 B each: the reserve has to clear that measurement")


def test_an_index_write_inside_the_tight_limit_but_under_the_reserve_is_refused(
        memories_root):
    """Clause 1 + clause 3's boundary, in one sweep: 602 B of room, then 601, then less.

    The on-disk file always sits 1,000 B under the tight limit — clear of the reserve — so
    every case here is a write that *grows* the index and still lands under it. That is the
    state no bound in this module refused before #3562, and it is the state that produced the
    orphan: room is a resource the next writer spends, and today a write may spend all of it.
    """
    session, root = memories_root
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    assert _reserve_probe(root, on_disk_room=1000, prospective_room=reserve) is None, (
        f"a write landing exactly ON the reserve ({reserve} B of room left) must be "
        "admitted: a floor that refuses its own figure is a ceiling with extra steps")
    msg = _reserve_probe(root, on_disk_room=1000, prospective_room=reserve - 1)
    assert msg is not None, (
        f"leaving {reserve - 1} B — one byte under the reserve — was admitted, so the floor "
        "is not a floor")
    assert f"{reserve:,}" in msg, f"the refusal does not name the reserve: {msg}"
    assert f"{reserve - 1:,}" in msg, f"the refusal does not name the room: {msg}"
    assert "1 B" in msg, f"the refusal does not name the shortfall: {msg}"
    assert "tight limit" in msg, f"the refusal lost the bound it is a floor under: {msg}"

    # The item's own live shape, one assertion per fact rather than one expression that
    # reads itself. 381 B is not a size this node invents: it is the room the triage probe
    # measured on the live index, and the shortfall is whatever the shipped reserve makes it,
    # so the pair below stays true if the line cap moves and false if the arithmetic does not.
    live_shape = _reserve_probe(root, on_disk_room=1000, prospective_room=381)
    assert live_shape is not None, (
        "a write leaving 381 B of room under the tight limit was admitted: that is the "
        "measured state of the live index, and the exact write that orphans a topic file")
    assert f"{381:,}" in live_shape, f"the refusal does not name the room: {live_shape}"
    assert f"{reserve - 381:,}" in live_shape, (
        f"the refusal does not name the shortfall the writer has to free: {live_shape}")


def test_a_shrinking_index_write_that_still_leaves_under_the_reserve_is_refused(
        memories_root):
    """Clause 1's whole point: the arm runs before the shrink escape, not after it.

    #3542 was a shrink — 20,460 B down to 20,255 B, leaving 225 B — and the escape at
    `app/memory_ceiling.py:333` returns None for every write smaller than the file, so that
    pass was never measured against anything. A reserve that sat below the escape would be
    tested only on growing writes and would leave the generator exactly where it found it.
    The other half of the node is what keeps the escape honest: a shrink that reaches the
    reserve lands, and a shrink of an over-limit file stays writable by the escape, or the
    guard refuses its own repair.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES

    msg = _reserve_probe(root, on_disk_room=200, prospective_room=381)
    assert msg is not None, (
        "a trim that leaves 381 B — 221 B under the reserve — was admitted because it shrank "
        "the file: this is #3542's pass, and it is the write that orphaned run 47")
    assert f"{reserve - 381:,}" in msg and f"{381:,}" in msg, (
        f"a shrink refused by the reserve must still name room and shortfall: {msg}")

    assert _reserve_probe(root, on_disk_room=200, prospective_room=reserve) is None, (
        "the same trim, freeing enough to reach the reserve, must land — the refusal names "
        "the shortfall so the writer can free it, which is what makes this a floor and not a "
        "deadlock for the one pass whose job is to free room")

    over = _index_linking("topics/a-topic", room=-1000, limit=limit)
    (root / "MEMORY.md").write_text(over, encoding="utf-8")
    assert len(over.encode()) > limit, "fixture is over the tight limit"
    assert ceiling.memory_write_error(
        root / "MEMORY.md", _index_linking("topics/a-topic", room=5_000, limit=limit)
    ) is None, "a shrinking repair of an over-limit index must stay writable"


def test_the_reserve_refusal_routes_to_a_linked_topic_file_and_never_to_a_trim(
        memories_root):
    """Clause 2: the advice is the merge, and no sentence tells the writer to trim.

    `index_tight_limit_error`'s own docstring gives the reason a bare number is the wrong
    refusal: a writer shown only a byte count trims an unrelated entry to squeeze its line
    in. So this pins the three figures the writer needs (reserve, room, shortfall), the named
    merge target reached the way `memory_add` takes it, and the ABSENCE of any instruction to
    shorten someone else's entry — the prohibition against it is present, which is the only
    way to state that rule and keep it readable.
    """
    session, root = memories_root
    topic = root / "memory" / "a-topic.md"
    topic.parent.mkdir(exist_ok=True)
    topic.write_text("# A topic\n\n" + "detail. " * 200, encoding="utf-8")   # ~1.6 KB of 32,768
    room = 381
    msg = _reserve_probe(root, on_disk_room=1000, prospective_room=room)
    assert msg is not None, "fixture must be a refused write"
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    assert f"{reserve:,}" in msg and f"{room:,}" in msg and f"{reserve - room:,}" in msg, msg
    # The discriminator has to be a sentence that exists on ONE arm only. Both refusals name
    # `dream-consolidation`, both name "Do not trim or shorten", and both quote the tight
    # limit, so asserting those three proves nothing about which route the writer was given —
    # which is how the first version of this node passed while grading the wrong branch.
    # "merge-into-a-linked-topic-file" is on the merge arm alone, and "This is a
    # consolidation, not a write" on the other, so each is asserted for its own arm and
    # against the other.
    assert "merge-into-a-linked-topic-file" in msg, (
        f"a linked topic with room is the route this item's whole argument points at, and the "
        f"refusal did not name it: {msg}")
    assert "This is a consolidation, not a write" not in msg, (
        f"the merge arm reached the consolidation arm's sentence: {msg}")
    assert "topics/a-topic" in msg and 'memory_add(file="topics/a-topic.md")' in msg, (
        f"the index links `topics/a-topic` and that file has kilobytes free, so the refusal "
        f"must send the detail there: {msg}")
    assert "dream-consolidation" in msg and "consolidation owed" in msg, msg
    assert not re.search(r"(?:^|\s)(?:trim|shorten|cut) (?:another|any other|an other|the "
                         r"other)\b", msg, re.I), (
        f"the refusal orders a trim of someone else's entry: {msg}")
    assert "Do not trim or shorten" in msg, (
        f"the refusal dropped the prohibition that keeps §2a-bis true: {msg}")


def test_the_reserve_refusal_with_no_linked_topic_room_reopens_through_consolidation(
        memories_root):
    """Clause 2's other arm, and the escape that keeps a floor from being a freeze.

    With every linked topic over its ceiling there is nowhere to merge, and the only action
    that reopens room under the tight limit is the dream pass. The refusal has to say so and
    to ask for the `consolidation owed` line, because a writer that cannot write and is not
    told to report it is how the shortfall stays invisible until the next orphan.
    """
    session, root = memories_root
    topic = root / "memory" / "a-topic.md"
    topic.parent.mkdir(exist_ok=True)
    topic.write_text("x" * ceiling.topic_ceiling("topics/a-topic"), encoding="utf-8")
    assert topic.stat().st_size >= ceiling.topic_ceiling("topics/a-topic"), (
        "the fixture's topic is not full, so the consolidation arm would not be reached")
    msg = _reserve_probe(root, on_disk_room=1000, prospective_room=100)
    assert msg is not None, "the write must stay refused"
    assert "dream-consolidation" in msg and "consolidation owed" in msg, msg
    assert "This is a consolidation, not a write" in msg, msg
    assert "merge-into-a-linked-topic-file" not in msg, (
        f"with every linked topic full the refusal invented a merge route: {msg}")
    assert "memory_add" not in msg, (
        f"a full topic was offered as a merge target: {msg}")


def test_the_reserve_leaves_user_md_alone_and_every_over_limit_refusal_unchanged(
        memories_root):
    """Clause 3's scope, clause 1's ordering, and clause 3's byte-for-byte text.

    The item's word is "byte for byte", and a test that re-derives each expectation from the
    same callees the function under test calls cannot fail on a rewording — it can only fail
    on routing. So the texts here are rendered by a copy of the guard loaded from the commit
    this branch descends from (`Base commit` of the round's run spec, which is the tree that
    shipped no reserve at all) and compared string-for-string with what this tree renders for
    the same bytes. A rewording in this round reddens this node; a cap change moves both sides
    together, which is exactly the property the previous version of this node did not have.

    Routing is graded beside the text, because the two are different claims: the callee that
    owns the sub-floor case must still own it, `USER.md` must never see the reserve, and a
    write the tight-limit refusal already refused must still hear that refusal first.
    """
    session, root = memories_root
    base = _base_memory_ceiling(root)
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES

    def both(text: str):
        """(this tree's answer, the pre-reserve tree's answer) for one prospective write."""
        return (ceiling.memory_write_error(root / "MEMORY.md", text),
                base.memory_write_error(root / "MEMORY.md", text))

    # A write that GROWS the file past its tight limit while the index-room budget is
    # nowhere near exhausted (`room` negative means the size is over the limit, so the
    # reserve arm is out of scope by its own bound and cannot be the answer): the refusal a
    # writer hears here is the tight-limit text, byte for byte as the pre-reserve tree
    # renders it for the same bytes.
    over = _index_linking("topics/a-topic", room=-4_000, limit=limit)
    assert limit < len(over.encode()) <= ceiling.memory_ceiling("MEMORY.md"), (
        "fixture is over the tight limit and still inside the hard ceiling, so the refusal "
        "under comparison is the tight-limit one and not a ceiling refusal")
    (root / "MEMORY.md").write_text(_index_linking("topics/a-topic", room=8_000, limit=limit),
                                     encoding="utf-8")
    assert not ceiling.overlong_index_lines(over), "no long-line refusal can answer first"
    got, was = both(over)
    assert was is not None, "the pre-reserve guard did not refuse this write at all"
    assert "INDEX_ROOM_RESERVE_BYTES" not in got + was, (
        f"the reserve arm spoke for a write that leaves NEGATIVE room ({limit - len(over.encode()):,} B), "
        "outside the `0 <= room < reserve` band the clause bounds it to — the tight-limit "
        f"refusal owns this case on both trees: {was!r}")
    assert got == was, (
        "the over-the-tight-limit refusal changed text:\n"
        f"  before: {was}\n  after:  {got}")
    assert "tight limit" in got, f"the refusal lost the bound it is a refusal over: {got}"

    # The sub-floor dead end, whose owner is `index_no_room_error`: text identical to the
    # pre-reserve tree, and identical to its own callee so the ownership is named too.
    floor = _index_linking("topics/a-topic", ceiling.TOPIC_LINE_MIN_BYTES - 1, limit)
    (root / "MEMORY.md").write_text(floor, encoding="utf-8")
    grown = floor + ("- [project] an entry with something worth recording → topics/a-topic\n"
                    "- [project] and a second entry the same write carries → topics/x\n")
    assert len(grown.encode()) > limit, "fixture is a growing write over the tight limit"
    assert ceiling.index_no_room_error(root / "MEMORY.md", "MEMORY.md", grown) is not None, (
        "the callee that owns the sub-floor case answers None here, so the comparison below "
        "would grade nothing")
    got, was = both(grown)
    assert got == was, (
        "the sub-floor refusal changed text:\n"
        f"  before: {was}\n  after:  {got}")
    assert got == ceiling.index_no_room_error(root / "MEMORY.md", "MEMORY.md", grown), (
        "the sub-floor refusal moved, so `index_no_room_error` no longer owns the case #2838 "
        "gave it")

    # A cap-exhausted board: the consolidation text, unchanged, with the reserve arm unable
    # to reach it (the file is over the tight limit, so the reserve returns None).
    tight = _index_linking("topics/a-topic", room=0, limit=limit)
    (root / "MEMORY.md").write_text(tight, encoding="utf-8")
    grew = tight + "- [project] one more line, short enough to pass the cap\n"
    got, was = both(grew)
    assert got == was, (
        "the consolidation escape's text changed, and that is the sentence every writer who "
        f"hits the cap is told:\n  before: {was}\n  after:  {got}")
    assert "consolidation owed" in got, got
    assert "INDEX_ROOM_RESERVE_BYTES" not in got, (
        f"a file already over its tight limit was handed the reserve ({reserve:,} B) instead "
        "of the consolidation route, which is the dead end this arm exists to replace")

    # `USER.md` is out of scope, and its own refusal is unchanged too. A USER.md write
    # GROWS the file past its tight limit, which is the only branch there that could
    # plausibly gain an arm; the reserve is defined on the index file, so reaching USER.md
    # would freeze the file the curator has to act on.
    user = "---\ntype: note\nsegment: memory\n---\n\n# User\n\n" + "filler " * 40 + "\n"
    assert len(user.encode("utf-8")) < ceiling.tight_limit("USER.md"), (
        "USER.md starts inside its own limit, so a refusal here can only come from a new arm")
    (root / "USER.md").write_text(user, encoding="utf-8")
    grew_user = user + "- [user] a preference the curator records later\n"
    got_user, was_user = (ceiling.memory_write_error(root / "USER.md", grew_user),
                          base.memory_write_error(root / "USER.md", grew_user))
    assert got_user == was_user is None, (
        f"the reserve reached USER.md, the one file the curator has to be able to write:\n"
        f"  this tree: {got_user!r}\n  pre-reserve tree: {was_user!r}")
    assert "INDEX_ROOM_RESERVE_BYTES" not in str(got_user), got_user


def _base_memory_ceiling(root: Path):
    """`app/memory_ceiling.py` from the commit BEFORE the reserve arm, loaded side by side.

    Read through git, not copied by hand: `git log -S` names the commit that introduced
    `INDEX_ROOM_RESERVE_BYTES`, and that commit's parent is the tree that shipped the refusals
    this item promises to leave byte-for-byte alone. The node asserts the parent really has no
    reserve in it, so if the archaeology ever lands on the wrong commit the node says so
    instead of comparing a tree against itself. Nothing here is a snapshot of text, which is
    what makes the comparison able to survive a cap change: both sides move together, and only
    a rewording inside the round moves one of them.
    """
    found = subprocess.run(
        ["git", "-C", str(ROOT), "log", "-S", "INDEX_ROOM_RESERVE_BYTES",
         "--format=%H", "--", "app/memory_ceiling.py"],
        capture_output=True, text=True, timeout=60)
    assert found.returncode == 0 and found.stdout.strip(), (
        f"cannot find the commit that introduced the reserve ({found.stderr.strip()[:200]}); "
        "the byte-for-byte comparison needs a real pre-reserve tree and refuses to guess one")
    introduced = found.stdout.split()[-1]
    src = subprocess.run(["git", "-C", str(ROOT), "show", f"{introduced}^:app/memory_ceiling.py"],
                         capture_output=True, text=True, timeout=60)
    assert src.returncode == 0, (
        f"{introduced}^ has no guard to read: {src.stderr[:200]}")
    assert "INDEX_ROOM_RESERVE_BYTES" not in src.stdout, (
        f"{introduced}^ already carries the reserve, so it is not the pre-reserve tree and the "
        "comparison below would be a tautology")
    ns: dict = {"__file__": str(ROOT / "app" / "memory_ceiling.py")}
    label = f"<memory_ceiling@{introduced[:8]}^>"
    exec(compile(src.stdout, label, "exec"), ns)
    # The guard answers only for a file under its own `MEMORIES_DIR` (module docstring,
    # :31), so the copy has to be pointed at the fixture the live module was pointed at.
    # Left at the real vault it would call every fixture path "an unrelated file" and
    # return None for all of them — a comparison of two refusals would then be a
    # comparison of two Nones and pass on nothing.
    ns["MEMORIES_DIR"] = root
    return SimpleNamespace(memory_write_error=ns["memory_write_error"],
                           tight_limit=ns["tight_limit"])

def test_the_reserve_refusal_is_deterministic_and_names_which_side_the_live_index_is_on():
    """The reserve's verdict comes from the arithmetic, not from how full the vault happens to be.

    The node this replaces padded the live index with filler until the padding would not fit,
    and then asserted `room < reserve` unconditionally. That room is `limit - reserve - (0 or
    one filler unit)` — always in the band just above the reserve — so the final assert passed
    only while the live index was already starved (room 427 B on 2026-10-31) and turned red the
    moment dream #47 did its job. A node that grades a refusal only in one state of the store
    is the same mistake as a guard that fires in only one: it stops being a check.

    So the refusal is now graded at a room COMPUTED from the reserve, at both edges of the
    boundary, and the live index is reported rather than assumed: the guard's answer on the
    live bytes must agree with the side of the reserve the measurement puts it on, which is
    true whichever side the board is on and false if the arm ever reads something other than
    `tight_limit - size`.
    """
    mem = Path.home() / "obsidian" / "lloyd"
    if not (mem / "MEMORY.md").is_file():
        pytest.skip("no vault")
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    unit = "- [project] filler entry that is comfortably short\n"
    assert len(unit) <= ceiling.INDEX_LINE_MAX_CHARS, "the filler is a legal index line"

    def at_room(room: int) -> str:
        """Index text whose encoded size is `limit - room`, exactly, byte-rule-clean."""
        head = "---\ntype: note\nsegment: memory\n---\n\n# Memory\n\n"
        n = (limit - room - len(head.encode())) // len(unit.encode())
        body = head + unit * n
        return body + " " * (limit - room - len(body.encode()))

    starved = at_room(reserve - 1)
    room_starved = limit - len(starved.encode())
    assert room_starved == reserve - 1, (
        f"the fixture is the one-byte-under case, not room {room_starved}")
    assert not ceiling.overlong_index_lines(starved), (
        "the refusal must not be the long-line rule wearing the reserve's clothes")
    msg = ceiling.memory_write_error(mem / "MEMORY.md", starved)
    assert msg is not None, (
        f"the item's probe — a `lloyd/MEMORY.md` write leaving {room_starved:,} B, one byte "
        f"under the {reserve}-byte reserve — was admitted, so the floor is not a floor")
    assert f"{reserve:,}" in msg and f"{room_starved:,}" in msg, msg
    assert "1 B" in msg, f"the shortfall the writer has to free is missing: {msg}"

    at_edge = at_room(reserve)
    room_edge = limit - len(at_edge.encode())
    assert room_edge == reserve, "the fixture is the exactly-the-reserve case"
    assert ceiling.memory_write_error(mem / "MEMORY.md", at_edge) is None, (
        f"a write leaving exactly the reserve — {room_edge:,} B — was refused, so the bound "
        "is `room >= reserve + 1` and a writer with room for two hook lines cannot land one")

    live = (mem / "MEMORY.md").read_text(encoding="utf-8")
    live_room = limit - len(live.encode())
    verdict = ceiling.memory_write_error(mem / "MEMORY.md", live)
    if live_room < reserve:
        assert verdict is not None, (
            f"the live index sits {live_room:,} B under the {reserve}-byte reserve and the "
            "guard does not say so: this is the starved state that orphaned run 47")
        assert f"{live_room:,}" in verdict and f"{reserve - live_room:,}" in verdict, verdict
    else:
        assert verdict is None, (
            f"the live index has {live_room:,} B of room, at or above the reserve, and the "
            f"guard refused it anyway: {verdict}")
def test_a_write_under_the_reserve_that_also_breaks_the_line_cap_is_told_the_line_first(
        memories_root):
    """Clause 3's ordering, at the new arm's own boundary.

    A writer whose index is short of room AND carries a 301-character line is refused twice
    over, and only one of those refusals is an edit it can make from the keyboard it is
    already at. `memory_write_error` asks the line cap first on the reserve path for the same
    reason the chain below asks it before the tight limit (#2637): the byte-rule refusal that
    wins must name the line to shorten, where the reserve refusal names a room to go and
    free. Both halves are asserted, because a mutant that returns the reserve text here is a
    mutant that sends a writer off to consolidate when its own line was the problem.
    """
    session, root = memories_root
    cap = ceiling.INDEX_LINE_MAX_CHARS
    long_line = "- [project] " + "a" * cap + " → topics/a-topic\n"
    assert len(long_line.rstrip("\n")) > cap, "the line is over the cap the guard enforces"
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    head = ("---\ntype: note\n---\n# Lloyd Long-Term Memory\n\n"
            "## Section\n- [project] filler entry that is comfortably short → topics/a-topic\n")
    filler = "- [project] filler entry that is comfortably short → topics/a-topic\n"
    body = head + long_line
    while len(body.encode()) + len(filler.encode()) <= limit - reserve + 500:
        body += filler
    (root / "MEMORY.md").write_text(body, encoding="utf-8")
    grown = body + filler
    assert len(grown.encode()) < limit, (
        "the write must stay inside the tight limit, or the tight-limit refusal answers this "
        "case and the ordering claim is graded on the wrong arm")
    msg = ceiling.memory_write_error(root / "MEMORY.md", grown)
    assert msg is not None, "the write is both over the cap and under the reserve"
    assert f"{cap}" in msg and "characters" in msg, (
        f"the long-line refusal did not answer first: {msg}")
    assert "leaving only" not in msg, (
        f"the reserve refusal answered a case the line cap owns: {msg}")
    assert msg == ceiling.index_line_length_error("MEMORY.md", grown), msg


# ── #3629: no lane can be handed a tight-limit refusal for a file it does not bound ──
#
# `memory_write_error` reaches `index_tight_limit_error` only inside
# `if index_bounds_apply(filename)`, so the arm this round adds was unreachable from the
# entry point — and the unreachable text is the defect, not a harmless dead branch. The
# round's own probe: one prospective `USER.md` write of 16,402 B (past the 13,107 B tight
# limit AND past the 16,384 B ceiling) drew `… or trim another entry in the same edit`
# from `memory_write_error`, and from a direct call
# `index_tight_limit_error('USER.md', …)` returned `Do not trim or shorten another entry
# to squeeze this one in`. Two refusals, opposite instructions, one file: any lane that
# asks this function a question the guard never asks it was told to do the thing the
# refusal it *does* receive forbids. The scope now lives in one predicate both sides read.


def test_the_tight_limit_refusal_answers_none_below_index_memory_file(memories_root):
    """Clause 3: the scope is inside the refusal, not only in the chain that calls it.

    Every non-index name is over its own tight limit in this fixture, so a refusal here
    is a live contradiction rather than a hypothetical one — and the index keeps its
    refusal unchanged, which is the half that stops the arm from narrowing the bound.
    """
    session, root = memories_root
    user = "- [user] " + "u" * 13_500 + "\n"
    size = len(user.encode("utf-8"))
    assert ceiling.tight_limit("USER.md") < size < ceiling.memory_ceiling("USER.md"), size
    assert ceiling.index_tight_limit_error("USER.md", user) is None, (
        "USER.md's only enforced write bound is its ceiling, so a tight-limit refusal for "
        "it is advice about a bound no guard applies to that file")
    assert ceiling.index_no_room_error(root / "USER.md", "USER.md", user) is None, (
        "the re-texted tight refusal must follow its own condition out of the file")
    assert ceiling.index_room_reserve_error(root / "USER.md", "USER.md", user) is None, (
        "the room reserve is index mechanics too, and answers from the same scope")
    assert ceiling.index_bounds_apply("USER.md") is False
    assert ceiling.index_bounds_apply(ceiling.INDEX_MEMORY_FILE) is True

    over_ceiling = "- [user] " + "u" * 17_000 + "\n"
    msg = ceiling.memory_write_error(root / "USER.md", over_ceiling)
    assert msg is not None and "ceiling" in msg, msg
    assert "tight limit" not in msg, (
        f"a USER.md ceiling refusal carried the tight-limit sentence too: {msg}")

    index = _index_of_size(ceiling.tight_limit("MEMORY.md") + 500)
    kept = ceiling.index_tight_limit_error("MEMORY.md", index)
    assert kept is not None and "20,480-byte tight limit" in kept, kept


def test_the_status_comment_no_longer_calls_the_tight_limit_a_write_bound_for_both_files():
    """Clause 4: the comment above `status()` is an artefact, so it is graded as one.

    It read: "`tight_limit` derives the same number the write guard refuses growth past —
    one definition, three readers", and the nightly lanes that produced the #3629 premise
    read exactly that sentence. The write guard refuses `USER.md` nothing until its
    ceiling, so the definition is shared and the enforcement is not. The node reads the
    comment out of the script's source, because a round that labelled the printed line and
    left the comment would still ship the false generality to the next reader — and it
    reads the guard's source too, because the predicate the instrument depends on is only
    one definition if the guard branches on it as well.
    """
    src = (ROOT / "scripts" / "memory" / "memory_ledger.py").read_text(encoding="utf-8")
    head = src[src.index("def status("):src.index("report = {}")]
    assert "INDEX_MEMORY_FILE" in head, head
    assert "app/memory_ceiling.py" in head, head
    assert "the write guard refuses growth past" not in head, head

    guard = (ROOT / "app" / "memory_ceiling.py").read_text(encoding="utf-8")
    body = guard[guard.index("def memory_write_error("):
                 guard.index("# ── the topic-file NAME bound")]
    assert body.count("index_bounds_apply(filename)") == 2, (
        "the entry point must branch on the predicate the instrument reads, at both of "
        "its scoped arms, or the predicate is a second definition of the scope free to "
        "drift from the guard")


# ── #3661: a repair write may spend the reserve ────────────────────────────────
#
# Two guardrails, no ordering, and the commit is the loser. The reverse-link arm of
# `validate_memory_index.py` (#2399) makes an unlinked topic file an error; Step 2.5 of the
# knowledge-write skill (#2173) forbids the `nightly: knowledge write` commit while `ok` is
# false; and the room reserve (#3562) refuses the one write that would clear the error,
# because a hook line costs more than the room the reserve leaves. #3661 read that off the
# live board: `lloyd/memory/a-vault-land-beaten-to-the-commit-by-the.md`, written by round
# #3417 on 2026-10-31 with no index line, `ok: false`, and a hook line 585 B short of the
# reserve — so the night's writes waited for the next night's unattributed pre-flight sweep.
#
# The fix is an exemption for ONE shape of write, in ONE arm: added lines that are nothing
# but hook lines for topic files that are on disk and unlinked (`index_repair_hook_slugs`,
# `app/memory_ceiling.py`). Every node below is therefore graded against what it does NOT
# exempt: the #3562 curation pass must still refuse with its old text (#3562's own run record
# is `~/lloyd-data/autonomy-runs/47/run_47_20261029_180839.md`), a dangling or duplicate
# pointer must still refuse, and the ceiling, the tight limit, the line floor and the sub-floor
# re-texting must answer a repair write with their text byte-for-byte unchanged. The seam this
# change crosses is the one the nightly stands at — the guard admits a write, the validator
# that gates the commit goes green — so clause 1's node runs both instruments over one fixture.

def _hook_line(slug: str, size: int) -> str:
    """A legal typed hook line for `slug` of exactly `size` bytes.

    Sized rather than written out because the room left over IS the branch on this path: the
    live hook line the item measured costs ~184 B, and a fixture that only approximates it
    would test whichever room its length happened to land on. The pad sits inside the hook
    text so the `→ topics/<slug>` pointer stays the line's tail, which is the shape
    `linked_topic_files` and the validator both read.
    """
    head, tail = "- [project] **Hook.** ", f" → topics/{slug}\n"
    pad = size - len(head.encode()) - len(tail.encode())
    assert pad >= 1, f"{size} B is under the shortest hook line for topics/{slug}"
    line = head + "h" * pad + tail
    assert len(line.encode()) == size, f"hook line is {len(line.encode())} B, not {size}"
    assert len(line.rstrip("\n")) <= ceiling.INDEX_LINE_MAX_CHARS, (
        "a fixture over the character cap would be refused by the line rule and the node "
        "would grade the wrong arm")
    assert ceiling.linked_topic_files(line) == [f"topics/{slug}"], line
    return line


def _repair_root(root: Path, on_disk_room: int, *, orphans: tuple[str, ...] = ("orphan-rule",),
                 linked: str = "linked-rule") -> str:
    """Write an index at `on_disk_room` bytes under the tight limit, plus its topic files.

    `linked` is on disk AND hooked by every line of the index; every name in `orphans` is on
    disk and unhooked — the state the item is about. Built through `_index_linking` so the
    file is sized to the byte, and the topic files are real because the exemption's whole
    condition is a fact about disk.
    """
    limit = ceiling.tight_limit("MEMORY.md")
    disk = _index_linking(f"topics/{linked}", room=on_disk_room, limit=limit)
    (root / "MEMORY.md").write_text(disk, encoding="utf-8")
    (root / "memory").mkdir(exist_ok=True)
    for slug in (linked, *orphans):
        (root / "memory" / f"{slug}.md").write_text(f"# {slug}\ndetail\n", encoding="utf-8")
    return disk


def test_linking_an_already_written_unlinked_topic_file_is_admitted_even_though_it_spends_the_reserve(
        memories_root):
    """Clause 1, end to end: the guard admits it and the instrument the commit is gated on goes green.

    The fixture is the item's live board to the byte: an index with 201 B of its 20,480 B
    tight limit free (`lloyd/MEMORY.md` measured 20,279 B at triage) and a ~184 B hook line
    for a topic file that is on disk and unhooked. That leaves 17 B — 585 B short of the
    reserve — so nothing but this exemption can admit it, and `ok: false` is the state that
    forbids the commit. Both instruments are run over the one fixture because the claim being
    pinned is across them: a node that asked only the guard would pass while the validator
    still reported the file unlinked, which is the opposite failure (#3545's clause 3 is the
    same principle at the commit boundary).
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    disk = _repair_root(root, on_disk_room=201)
    assert limit - len(disk.encode()) == 201, "the fixture is the live board's room"
    prospective = disk + _hook_line("orphan-rule", 184)
    room = limit - len(prospective.encode())
    assert room == 17, f"the write leaves {room} B, not the 17 B the live index would have"
    assert 0 <= room < reserve, "the exemption is only reachable inside the reserve's band"

    assert ceiling.index_repair_hook_slugs(root / "MEMORY.md", prospective) == frozenset(
        {"orphan-rule"}), "the exemption must name the file the write hooks"
    assert ceiling.memory_write_error(root / "MEMORY.md", prospective) is None, (
        "linking a topic file already on disk and unhooked was refused: that is the deadlock "
        "#3661, and it leaves the nightly with no commit path")

    vmi = _vmi()
    before = vmi.check(root, ceiling=ceiling.memory_ceiling("MEMORY.md"), mode="full")
    assert before["ok"] is False and before["topic_files_unlinked"] == 1, before["errors"]
    assert any("orphan-rule" in e for e in before["errors"]), before["errors"]
    (root / "MEMORY.md").write_text(prospective, encoding="utf-8")
    after = vmi.check(root, ceiling=ceiling.memory_ceiling("MEMORY.md"), mode="full")
    assert after["ok"] is True, f"the admitted write did not clear the gate: {after['errors']}"
    assert after["topic_files_unlinked"] == 0, after["unlinked_topic_files"]
    assert after["memory_md_bytes"] <= limit, after["memory_md_bytes"]


def test_the_repair_exemption_shelters_no_other_write(memories_root):
    """Clause 3: every shape that is not exactly "adds only hook lines" keeps the refusal.

    Each case is a write whose prospective text sits inside the tight limit and inside the
    reserve band, so the reserve is the arm being asked — and each adds something a single
    hook line over an unhooked slug is not. The list is the leak list from
    `index_repair_hook_slugs`'s docstring (and
    `test_the_leak_list_names_both_duplicate_link_shapes` is the node that reads that list, so
    the two cannot drift apart silently), and an exemption that lets any of them through stops
    being a repair route and becomes a way to buy a reserve-spending line.

    The disk fixture has 450 B of room and one hook line costs 184 B, so the two #3787 cases
    land at 82 B and 16 B respectively — both inside the 602 B band, which is what makes the
    refusal below the reserve's answer rather than another arm's.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    disk = _repair_root(root, on_disk_room=450)
    hook = _hook_line("orphan-rule", 184)
    filler = "- [project] filler entry that is comfortably short → topics/linked-rule\n"

    cases = {
        "a pointer to a slug with no file on disk": disk + _hook_line("no-such-rule", 184),
        "a pointer to a topic file the index already links": disk + _hook_line(
            "linked-rule", 184),
        "an INDENTED hook line, which links nothing": disk + "  " + hook,
        # The type tag is the one bound from ANOTHER owner this arm does ask, and it asks it
        # through `prompt_surface.untyped_entry_count` rather than a copy: an untyped line is an
        # error in the report the exemption exists to turn green, so admitting one would trade
        # `no index line links it` for `top-level entries carry no [type] tag`.
        "an untyped hook line, which the validator would error on": disk + (
            "- no type here → topics/orphan-rule\n"),
        "a bracket-escaped LITERAL bullet, not a typed entry": disk + (
            "- \\[summary\\] literal → topics/orphan-rule\n"),
        "a hook line plus any other added line": disk + hook + filler,
        # Byte-length-preserving on purpose (one word, same 11 characters): a shorter line
        # would move the file out of the band the reserve answers in, and the node would be
        # grading whichever arm the new size happened to land on.
        "a hook line plus one CHANGED line": disk.replace(
            filler, filler.replace("comfortably", "extremely"), 1) + hook,
        "a hook line paid for by REMOVING another line": disk.replace(filler, "", 1) + hook,
        "a hook line plus a bumped front-matter stamp": disk.replace(
            "---\ntype: note\n---", "---\ntype: note\ntimestamp: '2026-11-01'\n---") + hook,
        # ── the two shapes #3787 is about: one write, two bullets, ONE newly hooked slug.
        # The line-diff is a multiset, so a second bullet for a slug the write already hooks
        # has no residue, and `unlinked` is the ON-DISK index's gap — it never learns what this
        # write hooked — so each line clears the per-line test alone and the reserve pays for
        # one link twice. The SM_20261101_091244 review rung measured the identical pair;
        # #3787's triage measured the pair whose lines differ in length, which is why both are
        # here: the arm is the slug, so a case pinned only on byte-equal lines would leave the
        # second shape unpinned and re-openable by padding a bullet.
        "two identical hook lines for the same slug": disk + hook + hook,
        "two hook lines of different lengths naming the same slug": disk + hook + _hook_line(
            "orphan-rule", 250),
    }
    for label, prospective in cases.items():
        room = limit - len(prospective.encode())
        assert 0 <= room < reserve, (
            f"{label}: the fixture left {room} B, outside the band the reserve answers in, so "
            "the refusal below would be some other arm's and grade nothing")
        slugs = ceiling.index_repair_hook_slugs(root / "MEMORY.md", prospective)
        msg = ceiling.memory_write_error(root / "MEMORY.md", prospective)
        assert slugs == frozenset(), f"{label}: exempted anyway, slugs {slugs}"
        assert msg is not None, f"{label}: admitted, so the exemption leaks"
        assert "leaving only" in msg and f"{reserve:,}" in msg, (
            f"{label}: refused by the wrong arm, not the reserve: {msg}")


def test_a_two_slug_repair_write_is_still_exempt_though_a_second_line_for_one_slug_is_not(
        memories_root):
    """Clause 4 (and the guard's other edge): the arm is the SLUG, not the line count.

    Two writes over one fixture, the same byte length, differing only in which slug the second
    bullet names. The two-SLUG pair is the shape that has worked since 2026-11-03 — two orphan
    files written, both needing a hook line, one commit — and it must stay exempt even though
    the room left (266 B) is inside the 602 B reserve, which is the reserve's own refusal
    waiting for any write the arm does not shelter. The same-slug pair at the identical size is
    #3787: refused.

    Both halves are in one node because that is the only way to make the difference between
    them the thing under test: an over-tight guard that refuses any second added line reddens
    the first assertion, and the guard #3787 asked for reddens the second. A node per half
    would let each pass while the other arm was dead.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    reserve = ceiling.INDEX_ROOM_RESERVE_BYTES
    disk = _repair_root(root, on_disk_room=634, orphans=("orphan-rule", "orphan-two"))
    two_slugs = disk + _hook_line("orphan-rule", 184) + _hook_line("orphan-two", 184)
    room = limit - len(two_slugs.encode())
    assert room == 266, f"the write leaves {room} B, not the 266 B the fixture sizes for"
    assert 0 <= room < reserve, (
        f"{room} B is outside the band the reserve answers in, so the admission below would be "
        "some other arm's None and grade nothing")

    assert ceiling.index_repair_hook_slugs(root / "MEMORY.md", two_slugs) == frozenset(
        {"orphan-rule", "orphan-two"}), (
        "a repair write that hooks two DIFFERENT unhooked slugs lost its exemption: that is the "
        "11-03 pattern, and refusing it re-freezes the nightly the exemption exists to unstick")
    assert ceiling.memory_write_error(root / "MEMORY.md", two_slugs) is None, (
        "the two-slug repair was refused by an arm other than the exemption")

    one_slug = disk + _hook_line("orphan-rule", 184) + _hook_line("orphan-rule", 184)
    assert len(one_slug.encode()) == len(two_slugs.encode()), (
        "the two fixtures must differ only in the slug the second line names, or this node is "
        "comparing a shape against a size rather than the guard against the guard")
    assert ceiling.index_repair_hook_slugs(root / "MEMORY.md", one_slug) == frozenset(), (
        f"the second line for an already-hooked slug was exempted, slugs "
        f"{ceiling.index_repair_hook_slugs(root / 'MEMORY.md', one_slug)}: the reserve paid for "
        "one link twice")
    msg = ceiling.memory_write_error(root / "MEMORY.md", one_slug)
    assert msg is not None and "leaving only" in msg and f"{reserve:,}" in msg, (
        f"the same-slug pair was not refused by the reserve arm: {msg!r}")


def test_the_leak_list_names_both_duplicate_link_shapes():
    """Clause 1's second half: the docstring's leak list still lists what the guard enforces.

    `test_the_repair_exemption_shelters_no_other_write` opens by saying its cases ARE that
    leak list, which is a claim about prose in another file. Nothing read it, so a shortening
    pass over the docstring could drop a bullet and leave the two agreeing only in the
    generator's memory — the failure shape this repo keeps recording as an instrument and a
    guard disagreeing about a list. Whitespace is normalised so the pin is on the phrase, not
    on where the source happens to wrap.
    """
    doc = " ".join((ceiling.index_repair_hook_slugs.__doc__ or "").split())
    assert "EARLIER ADDED LINE OF THIS SAME WRITE" in doc, (
        "the leak list lost the bullet for a second added line to a slug the same write "
        "already hooks, which is the shape this function's `slugs - hooked` test enforces")
    assert "#2613/#2649's shape" in doc, (
        "the bullet the new one sits beside — a pointer to a slug the ON-DISK index already "
        "links — is gone, so the list no longer names the duplicate it was written for")


def test_a_repair_write_is_still_refused_by_every_other_arm_with_that_arm_s_own_text(
        memories_root):
    """Clause 4: the exemption is scoped to the reserve arm, and every other owner keeps its text.

    Each case is a genuine repair shape — added lines that are only hook lines for files on
    disk and unhooked — that also breaks a different bound. The expected answer is quoted from
    that bound's own function, so the assertion is byte-for-byte by construction rather than
    against a copy of a sentence that could be reworded into passing.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")

    # Over the tight limit: two hook lines, 150 B each, against 201 B of room.
    disk = _repair_root(root, on_disk_room=201, orphans=("orphan-rule", "orphan-two"))
    grown = disk + _hook_line("orphan-rule", 150) + _hook_line("orphan-two", 150)
    assert ceiling.index_repair_hook_slugs(root / "MEMORY.md", grown) == frozenset(
        {"orphan-rule", "orphan-two"}), "the shape is a repair"
    msg = ceiling.memory_write_error(root / "MEMORY.md", grown)
    assert msg == ceiling.index_tight_limit_error("MEMORY.md", grown), (
        f"a repair write over the tight limit did not get the tight-limit refusal verbatim: "
        f"{msg!r}")
    assert "inside the" not in msg, f"the reserve answered a write it must not reach: {msg}"

    # Sub-floor: the index holds 20 B, under the 24-byte floor of any typed line, and the
    # repair write goes over the limit — `index_no_room_error` owns that verdict (#2838).
    floor_disk = _repair_root(root, on_disk_room=20)
    sub_floor = floor_disk + _hook_line("orphan-rule", 100)
    msg = ceiling.memory_write_error(root / "MEMORY.md", sub_floor)
    assert msg == ceiling.index_no_room_error(root / "MEMORY.md", "MEMORY.md", sub_floor), (
        f"the sub-floor repair did not get the no-room re-texting verbatim: {msg!r}")
    assert "under the" in msg and str(ceiling.TOPIC_LINE_MIN_BYTES) in msg, msg

    # Over the character cap: a 301-character hook line is still refused, by the line rule.
    capped = _repair_root(root, on_disk_room=500)
    cap = ceiling.INDEX_LINE_MAX_CHARS
    long_hook = f"- [project] {'h' * (cap - len('- [project] '))} → topics/orphan-rule\n"
    assert len(long_hook.rstrip("\n")) > cap, "the line is over the cap the guard enforces"
    msg = ceiling.memory_write_error(root / "MEMORY.md", capped + long_hook)
    assert msg == ceiling.index_line_length_error("MEMORY.md", capped + long_hook), (
        f"an over-long hook line escaped the line cap: {msg!r}")

    # Over the ceiling itself: the ceiling is absolute and no exemption reaches it. The file
    # has to be built past 20,480 B to ask, so the room argument is negative on purpose.
    fat = _repair_root(root, on_disk_room=limit - 25_590)
    over_ceiling = fat + _hook_line("orphan-rule", 60)
    assert len(over_ceiling.encode()) > ceiling.memory_ceiling("MEMORY.md"), "fixture"
    msg = ceiling.memory_write_error(root / "MEMORY.md", over_ceiling)
    assert msg == ps.size_error("MEMORY.md", over_ceiling), (
        f"the ceiling refusal for a repair write is not the ceiling's own text: {msg!r}")


def _pre_repair_memory_ceiling(root: Path):
    """`app/memory_ceiling.py` from the commit BEFORE the repair exemption, loaded side by side.

    The same archaeology `_base_memory_ceiling` does for #3562: `git log -S` names the commit
    that introduced `index_repair_hook_slugs`, and its parent is the tree whose refusals
    clauses 2 and 4 promise are unchanged. Asserting the parent lacks the symbol is what keeps
    the comparison from becoming a tautology, and nothing here is a snapshot of a sentence, so
    a later cap change moves both sides together and only a rewording moves one.
    """
    found = subprocess.run(
        ["git", "-C", str(ROOT), "log", "-S", "index_repair_hook_slugs",
         "--format=%H", "--", "app/memory_ceiling.py"],
        capture_output=True, text=True, timeout=60)
    assert found.returncode == 0 and found.stdout.strip(), (
        f"cannot find the commit that introduced the exemption "
        f"({found.stderr.strip()[:200]}); the byte-for-byte comparison needs a real "
        "pre-exemption tree and refuses to guess one")
    introduced = found.stdout.split()[-1]
    src = subprocess.run(["git", "-C", str(ROOT), "show", f"{introduced}^:app/memory_ceiling.py"],
                         capture_output=True, text=True, timeout=60)
    assert src.returncode == 0, f"{introduced}^ has no guard to read: {src.stderr[:200]}"
    assert "index_repair_hook_slugs" not in src.stdout, (
        f"{introduced}^ already carries the exemption, so it is not the pre-exemption tree and "
        "the comparison below would be a tautology")
    ns: dict = {"__file__": str(ROOT / "app" / "memory_ceiling.py")}
    exec(compile(src.stdout, f"<memory_ceiling@{introduced[:8]}^>", "exec"), ns)
    ns["MEMORIES_DIR"] = root
    return SimpleNamespace(memory_write_error=ns["memory_write_error"],
                           tight_limit=ns["tight_limit"])


def test_the_reserve_refusal_and_every_other_refusal_are_byte_for_byte_what_the_pre_exemption_tree_said(
        memories_root):
    """Clauses 2 and 4: for every non-repair write, this tree and the pre-exemption tree answer identically.

    Clause 2's canonical case is #3562's own: a curation TRIM that leaves 225 B of room, which
    is a shrink (so the shrink escape would have let it through, which is how run 47's two
    topic files got orphaned) and adds no hook line (so it is not a repair). It is in the
    sweep below, and the sweep is compared against the old module's actual bytes rather than
    against text transcribed into this file — a transcription is a sentence that goes stale
    the next time anyone rewords a refusal, and clause 2 asks for the refusal text unchanged.
    The last assertion is what keeps the sweep from being a tautology: the exemption must move
    exactly one verdict, the repair write's, or the two trees are the same tree.
    """
    session, root = memories_root
    limit = ceiling.tight_limit("MEMORY.md")
    base = _pre_repair_memory_ceiling(root)
    filler = "- [project] filler entry that is comfortably short → topics/linked-rule\n"

    # (label, text on disk, prospective text). Every label is a write the exemption cannot
    # rescue: either its shape is not a repair, or its refusal belongs to an arm the
    # exemption does not reach. `disk_over_limit`/`trim_225` is #3562's pair to the numbers in
    # its own docstring: run 47 inherited an index 1,228 B OVER the tight limit and its curation
    # pass trimmed it down to 225 B of room, removing 1,453 B. It is a SHRINK, which is the
    # whole point — the shrink escape below `index_room_reserve_error` in `memory_write_error`
    # would have taken it, and no hook line is added, so the repair exemption cannot reach it.
    disk_over_limit = _repair_root(root, on_disk_room=-1_228)
    trim_225 = _index_linking("topics/linked-rule", room=225, limit=limit)
    assert len(trim_225.encode()) < len(disk_over_limit.encode()), (
        "the fixture stopped being the trim #3562 is about")
    sweep = {
        "the #3562 curation trim that leaves 225 B": (disk_over_limit, trim_225),
        "a growth write leaving 440 B": (_repair_root(root, on_disk_room=500),
                                         _repair_root(root, on_disk_room=500) + filler),
        "a growth write leaving exactly the reserve": (
            _repair_root(root, on_disk_room=ceiling.INDEX_ROOM_RESERVE_BYTES + 60),
            _repair_root(root, on_disk_room=ceiling.INDEX_ROOM_RESERVE_BYTES + 60) + filler),
        "a write over the tight limit": (_repair_root(root, on_disk_room=201),
                                         _grow_by(_repair_root(root, on_disk_room=201), 400)),
        "a write against an index under the line floor": (
            _repair_root(root, on_disk_room=20),
            _grow_by(_repair_root(root, on_disk_room=20), 100)),
        "a write carrying an over-long line inside the reserve band": (
            _repair_root(root, on_disk_room=500),
            _repair_root(root, on_disk_room=500)
            + "- [project] " + "h" * 300 + " → topics/orphan-rule\n"),
    }
    for label, (disk, prospective) in sweep.items():
        (root / "MEMORY.md").write_text(disk, encoding="utf-8")
        got = ceiling.memory_write_error(root / "MEMORY.md", prospective)
        was = base.memory_write_error(root / "MEMORY.md", prospective)
        assert got == was, (
            f"{label}: the exemption moved a non-repair verdict\n"
            f"  this tree: {got!r}\n  pre-exemption tree: {was!r}")

    # The curation case out loud, since clause 2 names it: refused, by the reserve, naming the
    # room and the shortfall it has to free.
    (root / "MEMORY.md").write_text(disk_over_limit, encoding="utf-8")
    msg = ceiling.memory_write_error(root / "MEMORY.md", trim_225)
    assert msg is not None, (
        "the #3562 curation pass — a shrink leaving 225 B, no hook line added — was admitted, "
        "which is the orphan generator restored")
    assert "leaving only 225 B" in msg, msg
    assert f"{ceiling.INDEX_ROOM_RESERVE_BYTES:,} B" in msg, msg

    # Non-vacuity: the one verdict the exemption is allowed to move.
    disk = _repair_root(root, on_disk_room=201)
    repair = disk + _hook_line("orphan-rule", 184)
    assert base.memory_write_error(root / "MEMORY.md", repair) is not None, (
        "the pre-exemption tree admitted the repair write, so this item's premise is false and "
        "the sweep above graded nothing")
    assert ceiling.memory_write_error(root / "MEMORY.md", repair) is None, (
        "the exemption moved no verdict at all")


#: The skill whose Step 2.5 pre-flight carries the linking remedy, as a path inside the
#: vault, and the heading that step owns. Prefix match on purpose: the heading line carries
#: the item that created the step (`… (#2173)`), so a re-worded tail is a renamed step, not
#: a deleted one, and only a step that is unreachable at all should redden this.
KNOWLEDGE_WRITE = "skills/nightly-reflection-knowledge-write"
STEP_2_5_HEADING = "Step 2.5: Memory-index pre-flight"

#: Each needle and the one remedy property it carries. One assert per needle, so a failure
#: names the needle it lost instead of reporting that the step "changed" — which is what
#: lets the fixture node below prove each of the four can go missing on its own.
STEP_2_5_REMEDY_NEEDLES = {
    "no index line links it": "no longer names the errors[] entry this remedy is for",
    "already on disk": "no longer says the topic file is already written, so the fix reads as "
                       "a rewrite rather than the one hook line that clears it",
    "unlinked": "no longer uses the guard's own word for the file, which is the word a run "
                "matches on when it reads the report",
    "reserve": "no longer says the repair write may spend reserve room, which is the half the "
               "job cannot guess: the guard refused this write for two nights",
}


def _step_2_5_span(folder: Path) -> str:
    """The Step 2.5 text as the skill FOLDER reassembles it, scoped to that step's heading.

    #4829 folded the step out of `SKILL.md` into
    `skills/nightly-reflection-knowledge-write/step-2-5-memory-index-preflight.md` (vault
    `a4adb6ff2`, 2026-12-03) because the body sits past `SKILL_BODY_CHAR_CAP`
    (`scripts/automod/vault_round.py`) and can only shrink. The reader that was here before
    — `text[text.index("## Step 2.5"):]` over `SKILL.md` — died on that move with
    `ValueError: substring not found`, which is #4845 node 2: the prose was MOVED and the
    rail reported it DELETED.

    `disk_skill_folder` reassembles the halves. A sibling's section is spliced beneath the
    heading it shares with `SKILL.md`; a heading `SKILL.md` no longer carries is appended
    whole, heading line included, so the section keeps a span of its own. Grading that span
    rather than the whole union keeps the property the old slice had: a needle parked under
    some other heading, in the body or in a sibling, is still outside it. This is the same
    route #4829 took for the step's other assertions, in
    `tests/test_vault_round_skill_gate.py` under
    `test_the_knowledge_write_skill_carries_a_memory_index_pre_flight`.
    """
    union = disk_skill_folder(folder, encoding="utf-8")[1]
    spans = {title: (body_start, body_end)
             for title, _line_start, body_start, body_end in sections(union)}
    own = sorted(t for t in spans if t.startswith(STEP_2_5_HEADING))
    assert own, (
        f"{folder.name}: the step's text is not reachable as a section of the skill folder — "
        f"no heading of {sorted(spans)[:8]} starts with {STEP_2_5_HEADING!r}. Either the step "
        "is gone or a fold moved it somewhere `disk_skill_folder` does not read, and in both "
        "cases a run following the body's pointer finds no remedy to apply")
    start, end = spans[own[0]]
    return union[start:end]


def _assert_step_2_5_names_the_remedy(step: str) -> None:
    """Every remedy property, graded over the span handed in — not over a file.

    Kept separate from the reader so the fixture node can hand it a span this module wrote:
    a needle-scoped grader is only worth having if a test can show it going red per needle.
    """
    for needle, why in STEP_2_5_REMEDY_NEEDLES.items():
        assert needle in step, (
            f"Step 2.5 {why}. Step 2.5 is what turns `ok: false` into a forbidden commit, so "
            "a remedy the guard admits but the skill does not name is a remedy no nightly "
            "will use — the 2026-11-01 job read \"fix or revert every file named in "
            "`errors[]`\" and had no route to fix it.")


@pytest.mark.live_vault
def test_the_knowledge_write_skill_names_linking_an_unlinked_topic_file_as_the_remedy():
    """Clause 5, the half that lives in the vault: Step 2.5 has to say what to DO about this errors[] entry.

    Step 2.5 is what turns `ok: false` into a forbidden commit, so a remedy the guard admits
    but the skill does not name is a remedy no nightly will use — the 2026-11-01 job read
    "fix or revert every file named in `errors[]`" and had no route to fix it. Marked
    `live_vault` for the reason pytest.ini gives: the skill is a live file another job owns,
    and the gate must not fail one author for the previous one's edit. The assertion itself is
    unconditional when the vault is there — it is the pin, not a report.

    It grades the skill FOLDER, not `SKILL.md` alone (#4845 clause 1), because #4829 folded
    this step's text into a sibling and the whole reason that move is not a defect is that it
    kept every property asserted here. Two guards keep the widening honest rather than
    convenient: the span is section-scoped (see `_step_2_5_span`), and the fold must still be
    a fold — at least one needle has to live OUTSIDE the body, or this node is back to grading
    only `SKILL.md` and the widened reader is decorative.
    `test_a_knowledge_write_folder_that_drops_a_needle_fails_naming_it` is the negative
    control, since a reader that reads more files passes more easily.
    """
    folder = Path.home() / "obsidian" / KNOWLEDGE_WRITE
    if not (folder / "SKILL.md").exists():
        pytest.skip("no vault")
    step = _step_2_5_span(folder)
    _assert_step_2_5_names_the_remedy(step)
    body = (folder / "SKILL.md").read_text(encoding="utf-8")
    assert any(n not in body for n in STEP_2_5_REMEDY_NEEDLES), (
        "every remedy needle is present in `SKILL.md` again, so this node grades nothing the "
        "fold moved — which is only correct if the fold was itself undone. Un-folding needs "
        "the sibling deleted and the body's pointer sentence rewritten alongside it "
        "(`SKILL_BODY_CHAR_CAP` refuses a body that grows, so this is a human edit); until "
        "then, narrow this node back rather than leave it red.")


def test_a_knowledge_write_folder_that_drops_a_needle_fails_naming_it(tmp_path):
    """#4845 clause 2: the folder-reading remedy node still reddens, and says which needle.

    A folder under `tmp_path` shaped like the folded one on today's vault: the body keeps
    the pointer prose and NOT the `## Step 2.5` heading, and one sibling carries the heading
    and the step's text. The complete folder passes; then each of the four remedy needles is
    removed in turn and the same grader must FAIL, naming that needle. This is what stops
    clause 1 from being satisfied by a reader with no teeth: skipping, or finding the needle
    in some file the step does not own, would both read green here.
    """
    body = (
        "---\nname: nightly-reflection-knowledge-write\n---\n"
        "# Nightly Reflection — Knowledge Write\n\n"
        "## Step 2: Execute Writes in Priority Order\n\n"
        "Memory-index pre-flight runs first — `step-2-5-memory-index-preflight.md`.\n\n"
        "## Step 3: Commit\n")
    step_lines = [
        "## Step 2.5: Memory-index pre-flight — BEFORE the Step 3 commit (#2173)",
        "",
        "Run the validator over the whole index; a report that is not ok forbids the commit.",
        "State the finding: no index line links it.",
        "The topic file is already on disk.",
        "So the fix is to link the unlinked file with a hook line.",
        "The repair write may spend reserve room.",
    ]

    def folder_with(dropped: str | None = None) -> Path:
        # `None`, not `""`, is the "drop nothing" signal: the empty string is a substring of
        # every line, so an empty default here would silently write an empty sibling and the
        # complete-folder control below would fail for the wrong reason.
        folder = tmp_path / "skills" / "nightly-reflection-knowledge-write"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(body, encoding="utf-8")
        kept = [line for line in step_lines if dropped is None or dropped not in line]
        (folder / "step-2-5-memory-index-preflight.md").write_text(
            "---\nname: nightly-reflection-knowledge-write\n---\n\n" + "\n".join(kept) + "\n",
            encoding="utf-8")
        return folder

    complete = folder_with()
    assert STEP_2_5_HEADING not in (complete / "SKILL.md").read_text(encoding="utf-8"), (
        "the fixture body carries the step's own heading, so it is no longer the folded shape "
        "this node exists to read")
    _assert_step_2_5_names_the_remedy(_step_2_5_span(complete))

    for needle in STEP_2_5_REMEDY_NEEDLES:
        span = _step_2_5_span(folder_with(dropped=needle))
        assert needle not in span, f"the fixture still carried {needle!r} after dropping it"
        assert all(other in span for other in STEP_2_5_REMEDY_NEEDLES if other != needle), (
            f"dropping {needle!r} also dropped another needle, so this variant proves nothing "
            "about the four failing independently")
        with pytest.raises(AssertionError) as excinfo:
            _assert_step_2_5_names_the_remedy(span)
        assert needle in str(excinfo.value), (
            f"the grader went red without naming {needle!r}: {excinfo.value}")


def test_the_validator_comments_state_the_rule_and_not_a_count_snapshot():
    """Clause 5, the repo half: both comments that asserted the live unlinked count is 0 now state a rule.

    `scripts/memory/validate_memory_index.py` carried "the count over the live vault is 0" in
    its header and "No baseline: the live count is 0" on the reverse-link arm (#3539's triage
    read the second one as a reason to close the disposition arm, and #3661 found the live
    count is not 0). A count in a comment is a claim with no owner and no check: the file
    measures the count and prints it, so the sentence was false the night a file landed. These
    assertions are deliberately negative about figures — the rule is that the script never
    asserts one — and positive about the remedy, because a comment that only retreats to
    vagueness leaves the next reader with no route either.
    """
    src = VALIDATOR.read_text(encoding="utf-8")
    assert "live count is 0" not in src, "a comment still asserts a count snapshot"
    assert "the live vault is 0" not in src, "the header still asserts a count snapshot"
    assert src.count("index_repair_hook_slugs") >= 2, (
        "neither comment names the guard arm that makes the remedy executable")
    header, arm = src[:src.index("def ")], src[src.index("# The reverse direction"):]
    assert "MEASURES" in header, "the header must say the count is measured, never remembered"
    assert "hook line" in header and "hook line" in arm.lower(), (
        "the comments must name the one write that clears an unlinked file")


# ── #3729: a line the ledger can never retire is refused on the write path ───
#
# `representable()` (`scripts/memory/memory_ledger.py`) has always been able to tell,
# from an entry line alone, that no ledger row will ever cover it: the anchor holds the
# row's field delimiter `|`, or it opens and closes on a backtick. Until #3729 its only
# caller was `status` itself, so the only reader of the verdict was the report that
# prints it — and 2026-11-02 shipped one such line (`(2026-11-02) **`git show X |
# python3 - <<'PY'` reads no bytes…**, whose anchor trips the pipe) while `status`
# printed `unrepresentable: 1` and no writer was told. These tests are the write-path
# half: the refusal, all five lanes, and the scoping that keeps the guard off the
# lines a write did not add.

#: A hook whose first 60 characters hold a pipe: the row parser cuts the anchor at it,
#: so `representable()` answers False and `status` counts the line `unrepresentable`.
PIPE_LINE = "- [project] (2026-11-02) **`grep -rn foo | head` proves the strand.**"

#: A hook that opens AND closes on a backtick, which no reader can tell from the
#: legacy form where a row wrapped its anchor in backticks
#: (`memory_ledger._anchor_field` strips one such pair).
BACKTICK_LINE = "- `short hook wrapped entirely in backticks`"

_INDEX_HEAD = """---
type: note
---
# Lloyd Long-Term Memory

## Key Knowledge
- [project] (2026-09-11) **A clean line with a real hook.** → topics/a-clean-line
"""


def test_memory_write_error_refuses_an_added_line_the_ledger_can_never_carry(memories_root):
    """#3729 clause 1: `memory_write_error` refuses an added unrepresentable line.

    The refusal names the line, which of the two rules it broke (the field delimiter
    `|` inside the 60-character anchor, or an anchor opening AND closing on a
    backtick), and the repair — the same shape as the long-line refusal, which goes
    first among the existing arms precisely because it names an edit this write can
    make. `status`'s own word `unrepresentable` is quoted so the writer can grep what
    it just produced.
    """
    session, root = memories_root
    path = root / "MEMORY.md"
    path.write_text(_INDEX_HEAD, encoding="utf-8")

    msg = ceiling.memory_write_error(path, _INDEX_HEAD + PIPE_LINE + "\n")
    assert msg is not None, "a pipe-bearing added line reached the disk unrefused"
    assert "can never carry" in msg, msg
    assert "grep -rn foo | head" in msg, msg          # the line itself
    assert "field delimiter" in msg, msg              # which rule it broke
    assert "'|'" in msg, msg             # the delimiter itself, quoted: clause 2's wording
    assert "unrepresentable" in msg, msg              # status's own word for it
    assert "Rewrite the hook" in msg, msg             # the repair, not just the number

    msg2 = ceiling.memory_write_error(
        path.parent / "USER.md", path.read_text() + "\n" + BACKTICK_LINE + "\n")
    assert msg2 is not None and "backtick" in msg2, msg2

    # A write that adds nothing the ledger cannot carry is not refused by this arm.
    assert ceiling.memory_write_error(
        path, path.read_text()
        + "- [project] (2026-11-03) **A second clean line.** → topics/two\n") is None


def test_an_unrepresentable_line_is_refused_by_every_writer(memories_root):
    """#3729 clause 2: the five lanes that can rewrite MEMORY.md all refuse one line.

    `memory_add`, `memory_replace`, `Write`, `Edit` and `vault_write` all reach the file
    and all call `memory_write_error` before writing, so one arm covers five doors —
    this is the pin that keeps a future lane from being added beside the check. Each
    lane is driven on the SAME resolved path with the SAME added line, and every one
    has to leave the bytes untouched: a refusal that writes anyway is worse than no
    guard, because the line is then on disk with no message attached to it.
    """
    import json as _json

    from agent_mcp import builtin_fs, vault
    session, root = memories_root
    path = root / "MEMORY.md"
    path.write_text(_INDEX_HEAD, encoding="utf-8")
    before = path.read_bytes()
    monkeypatch_vault = pytest.MonkeyPatch()
    monkeypatch_vault.setattr(vault, "VAULT", root.parent)
    monkeypatch_vault.setattr(vault, "AUDIT_LOG_DIR", root.parent / "audit")
    monkeypatch_vault.setattr(vault, "AUDIT_LOG_FILE",
                              root.parent / "audit" / "writes.jsonl")
    try:
        lanes = {
            "memory_add": lambda: session._memory_add(
                # A bullet, the way the tool is really called: `_memory_add` stamps
                # the date and `add_entry` appends, so a bullet-less entry would not
                # be a loaded line at all and the guard would be right to skip it.
                {"type": "project",
                 "entry": "- **`grep -rn foo | head` proves it.**"}),
            "memory_replace": lambda: session._memory_replace(
                {"file": "MEMORY.md", "old_text": "A clean line with a real hook.",
                 "new_text": "**`grep -rn foo | head` replaces it.**"}),
            "Write": lambda: builtin_fs._write(
                {"file_path": str(path),
                 "content": _INDEX_HEAD + PIPE_LINE + "\n"}),
            "Edit": lambda: builtin_fs._edit(
                {"file_path": str(path),
                 "old_string": "- [project] (2026-09-11) **A clean line",
                 "new_string": PIPE_LINE[:55], "replace_all": True}),
            "vault_write": lambda: vault._vault_write(
                {"path": "lloyd/MEMORY.md",
                 "content": _INDEX_HEAD + PIPE_LINE + "\n"}),
        }
        for name, call in lanes.items():
            out = call()
            text = out if isinstance(out, str) else _json.dumps(out)
            assert "error" in text, (name, out)
            assert "can never carry" in text, (name, out)
            assert path.read_bytes() == before, f"{name} refused AND wrote"
    finally:
        monkeypatch_vault.undo()


def test_the_guard_off_a_line_the_file_already_holds_adds_no_freeze(memories_root):
    """#3729 clause 3: the arm reads only what a write ADDS, so it is not a freeze.

    The live `lloyd/MEMORY.md` holds one unrepresentable line today. An arm that read
    the whole prospective text would refuse every future write to that file — including
    the reword that would fix it — which is #2838's unfollowable refusal and #3416's
    self-locked index in a new costume. The mechanism is the one `index_repair_hook_slugs`
    already uses: read the file as it stands, diff whole lines, and ask only about the
    lines that are new. A write that removes the bad line must therefore be accepted,
    and a shrink that adds nothing must be too.
    """
    session, root = memories_root
    path = root / "MEMORY.md"
    path.write_text(_INDEX_HEAD + PIPE_LINE + "\n", encoding="utf-8")

    # Same line already on disk, nothing new added: a shrink (dropping an unrelated
    # clean line) still goes through.
    shrunk = (_INDEX_HEAD.replace(
        "- [project] (2026-09-11) **A clean line with a real hook.** → topics/a-clean-line\n",
        "") + PIPE_LINE + "\n")
    assert ceiling.memory_write_error(path, shrunk) is None

    # Replacing the unrepresentable line with a clean one is the repair itself, and it
    # has to be writable or the guard is the bug it was built to catch.
    repaired = _INDEX_HEAD + "- [project] (2026-11-03) **A readable hook.** → topics/three\n"
    assert ceiling.memory_write_error(path, repaired) is None

    # And the same bad line again, added a SECOND time, is still refused: the set
    # difference is by content, so a duplicate of an on-disk unrepresentable line is a
    # line this write adds.
    # Named asserts, not a `.count(...)`-style probe: a refusal that merely QUOTES the
    # prospective line satisfies a count of that line's text, so an unrelated arm (the room
    # reserve, the long-line cap) would pass this node with the addition arm never tested.
    # `"can never carry"` is this arm's own sentence and `1 index line(s)` is its own count
    # — the duplicate counted as exactly one add, by the arm that refuses adds.
    dup = ceiling.memory_write_error(path, path.read_text() + PIPE_LINE + "\n")
    assert dup is not None, "a duplicate of an on-disk unrepresentable line was accepted"
    assert "can never carry" in dup, ("the refusal came from another arm", dup)
    assert "1 index line(s)" in dup, ("the duplicate was not counted as exactly one add", dup)


# ── #3990: the option-(a) note says the ownership key is RULED, not owed ─────────
#
# `app/memory_ceiling.py`'s #3661 block was the only place in the repo carrying "ownership has
# to key on the commit that added the file or on a disposition row, and that ruling is owed" —
# a claim #3545's owed-check ruling of 2026-11-06 had already refuted, and a carried-forward
# "still owed" sentence is re-cited by every later run and re-derived by none. A comment pin
# that only greps its own words passes forever, so one node per acceptance clause reads the
# block as text AND the identifiers it cites as code: write "owed" back, re-word the key to
# "the commit that added the file", rename `added_topic_paths` or `DISPOSITION_FIELD`, or ship
# the disposition arm in the validator, and the node for that clause reddens. The clause-3
# reading that speaks about the vault (`0 disposition rows today`) is the one an in-repo string
# pin cannot settle, so `test_the_note_s_disposition_row_count_matches_the_live_ledger` crosses
# that boundary with the rail's own parser, marked `live_vault` as every other reader of the
# live vault in this file is.


def _comment_block_3661() -> str:
    """The #3661 comment block in `app/memory_ceiling.py`, whitespace-flattened.

    Sliced between its own rule and the first `def` below it rather than by line number,
    because the whole point of that block is that it is comment-only and line-neutral;
    flattening is what stops a harmless re-wrap failing a phrase check.
    """
    src = (ROOT / "app" / "memory_ceiling.py").read_text(encoding="utf-8")
    start = src.index("# ── #3661: a repair write may spend the reserve")
    end = src.index("def unlinked_topic_slugs", start)
    return " ".join(src[start:end].split())


def test_the_option_a_note_says_the_key_is_ruled_not_owed():
    """#3990 clause 1: the outstanding-ruling claim is gone and the ruling is cited by date.

    `that ruling is owed` is searched in the whole file because it is the exact string the
    item's acceptance check greps, so this node fails on the bug exactly as filed. `is owed`
    is checked inside the block too: "the key is still owed" would be the same rot re-worded.
    The surviving `owed` is the job's own name in `owed-check`, which the citation needs — so
    the node bans the reading, not the letters.
    """
    src = (ROOT / "app" / "memory_ceiling.py").read_text(encoding="utf-8")
    block = _comment_block_3661()
    assert "that ruling is owed" not in src, "the file carries the acceptance check's string"
    assert "is owed" not in block, ("the note still calls a ruling outstanding", block)
    assert "RULED" in block and "not owed" in block, block
    assert "#3545" in block and "owed-check" in block and "2026-11-06" in block, \
        "the note stopped citing the ruling that settled the key"


def test_the_option_a_note_names_the_add_side_key_by_its_shipped_identifier():
    """#3990 clause 2: the add-side key is `added_topic_paths`, keyed on staged adds.

    The false note pointed at "the commit that added the file" — a blame, which is precisely
    what #3545's ruling replaced with a shipped function. So the node bans that phrase and
    requires the real identifier and the flag it keys on, then checks BOTH against
    `scripts/util/orphan_topic_findings.py`: a comment that cites a renamed symbol is the same
    rot one commit later, so the citation is graded against the module, not against prose.
    """
    block = _comment_block_3661()
    orphans = (ROOT / "scripts" / "util"
               / "orphan_topic_findings.py").read_text(encoding="utf-8")

    assert "added_topic_paths" in block and "--diff-filter=A" in block, block
    assert "commit that added the file" not in block, \
        "the note points at a blame of a commit instead of the shipped key"
    assert "def added_topic_paths" in orphans, \
        "the note's add-side key was renamed and the comment is now a false citation"
    assert "--diff-filter=A" in orphans, \
        "the add-side key no longer keys on staged adds, so the note's flag is stale"


def test_the_option_a_note_names_the_disposition_side_and_its_empty_reading():
    """#3990 clause 3: the disposition side is `DISPOSITION_FIELD`, read by `dispositioned_slugs`.

    Both live in the module the add-side key does, and the note states the reading that
    follows from the ledger being empty today: `holding 0 rows today`, so the arm is
    `defined-but-empty` and `every unlinked add is refused` — the safe direction.

    The row count is the one figure here pinned as text rather than measured, and
    `test_the_note_s_disposition_row_count_matches_the_live_ledger` is what keeps that honest:
    it re-measures the same ledger across the repo→vault boundary with the module's own
    parser. When it reddens because a writer added a disposition row, the note's sentence, the
    `holding 0 rows today` pin below and the live node are re-pointed in ONE commit — which is
    the repair the item hands to owed-check.
    """
    block = _comment_block_3661()
    orphans = (ROOT / "scripts" / "util"
               / "orphan_topic_findings.py").read_text(encoding="utf-8")

    for name in ("DISPOSITION_FIELD", "dispositioned_slugs",
                 "lloyd/reviews/memory-md-retired.md", "holding 0 rows today",
                 "defined-but-empty", "every unlinked add is refused"):
        assert name in block, ("the note no longer names", name)
    assert "DISPOSITION_FIELD = " in orphans and "def dispositioned_slugs" in orphans, \
        "the note's disposition side was renamed and the comment is now a false citation"


@pytest.mark.live_vault
def test_the_note_s_disposition_row_count_matches_the_live_ledger():
    """#3990 clause 3's dated reading, measured across the boundary the comment speaks across.

    The paragraph asserts something about a file outside this repository — that
    `lloyd/reviews/memory-md-retired.md` holds 0 `**Topic file disposition:**` rows — so an
    in-repo string pin can be satisfied while the vault says otherwise. This node counts the
    rows with the rail's OWN parser and constants (`_FIELD_LINE_RE`, `DISPOSITION_FIELD`,
    `LEDGER_REL`, imported rather than re-typed, so a rename lands here too) and compares that
    count with the number the comment states. It therefore stays true while the comment is
    true and goes false the moment the two part, instead of pinning 0 forever.

    Marked `live_vault` for the reason pytest.ini gives: the gate runs `-m "not live_vault"`,
    and the live vault is a file another job owns — this assertion is the nightly/owed-check
    pass that re-points the dated sentence, not a round's.
    """
    from scripts.util import orphan_topic_findings as otf

    ledger = Path.home() / "obsidian" / otf.LEDGER_REL
    if not ledger.is_file():
        pytest.skip("no vault")
    text = ledger.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines()
            if (m := otf._FIELD_LINE_RE.match(ln))
            and m.group("label").strip().rstrip(":").strip().lower()
            == otf.DISPOSITION_FIELD]

    block = _comment_block_3661()
    stated = re.search(r"holding (\d+) rows today", block)
    assert stated, ("the note stopped stating its row count with its date", block)
    assert int(stated.group(1)) == len(rows), (
        f"the note says {stated.group(1)} disposition rows and the live ledger holds "
        f"{len(rows)}: re-point the sentence in app/memory_ceiling.py together with the "
        "'holding 0 rows today' pin in "
        "tests/test_memory_index_cap.py::"
        "test_the_option_a_note_names_the_disposition_side_and_its_empty_reading"
    )
    assert ("defined-but-empty" in block) == (len(rows) == 0), (
        "the note's defined-but-empty claim no longer matches the ledger's row count")
    assert (len(otf.dispositioned_slugs(text)) == 0) == (len(rows) == 0), \
        "the ledger's disposition rows name no path: the arm is empty for a reason the " \
        "note does not state"


def test_the_option_a_note_says_why_option_a_stays_untaken_at_the_validator():
    """#3990 clause 4: option (a) is untaken, and the validator is the reason it stays so.

    Three facts, each checked against the file it describes rather than quoted: the note names
    `scripts/memory/validate_memory_index.py` by its real path, says that file has
    `no disposition arm`, and says its reverse arm records an unlinked topic file
    `as an error, not a warning` — crediting #3539's `unnecessary` closure as the reason no
    validator-side exemption was ever built. The structural halves are what rot silently, so
    they are read from the validator: it still records findings through `errors.append`, it
    carries no warning channel, and `disposition` appears nowhere in it. Build the ownership
    arm there and this node fails — which is the moment the paragraph gets rewritten, not
    re-cited.
    """
    block = _comment_block_3661()
    validator = VALIDATOR.read_text(encoding="utf-8")

    for name in ("scripts/memory/validate_memory_index.py", "no disposition arm",
                 "#3539", "unnecessary", "as an error, not a warning"):
        assert name in block, ("the note no longer names", name)
    assert "errors.append" in validator, \
        "the validator's reverse arm no longer records an unlinked topic file as an error"
    assert not re.search(r"\bwarnings?\.append", validator), \
        "the validator gained a warning channel: the note's error-not-warning half is stale"
    assert "disposition" not in validator.lower(), \
        "the validator grew the ownership arm option (a) was deferred for: rewrite the note"
