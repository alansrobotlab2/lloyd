"""#1487 — the ADD / UPDATE / NOOP write gate in front of `fact_add`.

A paraphrase of a fact the entity already holds in that category walks through
#499's verbatim guard. `agent_mcp/fact_write_gate.py` asks djev one question
about the lexically closest active fact and, under `mode`, either writes
nothing (NOOP), supersedes that one fact (UPDATE: new appended, old stamped
`expired_at`), or appends as today (ADD). Every djev failure is ADD.

djev is stubbed at `app.djev.ask_sync` with a real server-shaped payload, so
`fact_write_gate.ask` and the `Answers` normalisation run for real.

Run: .venvs/lloyd/bin/python -m pytest tests/test_fact_write_gate.py
"""
import datetime
import gzip
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_mcp import _shared, fact_write_gate as gate, facts, retrieval  # noqa: E402
from app import djev, kg_store, paths  # noqa: E402
from app.data_root import production_data_root  # noqa: E402
from tests._live_data import require_live_data  # noqa: E402
from tests.board_presence import vault_root  # noqa: E402

ENTITY, CAT = "Zedlink", "state"
OLD = "stream_chat races SSE line reads against cancel_event to allow Stop during prefill"
PARAPHRASE = "stream_chat races SSE line reads against a cancel event to allow stopping during prefill"
RICHER = ("stream_chat races SSE line reads against cancel_event to allow Stop during "
          "prefill in client.py")
OTHER = "Zedlink runs on the tailnet behind the office router"


@pytest.fixture
def tree(tmp_path, monkeypatch):
    root = tmp_path / "facts"
    root.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    monkeypatch.setattr(_shared, "FACTS_ROOT", root)
    monkeypatch.setattr(_shared, "ALIASES_PATH", root / "entity-aliases.json")
    monkeypatch.setattr(_shared, "_entity_dirs_cache", None)
    monkeypatch.setattr(facts, "FACTS_ROOT", root)
    monkeypatch.setattr(retrieval, "FACTS_ROOT", root)
    monkeypatch.setattr(paths, "FACT_WRITE_GATE_LOG", tmp_path / "fact-write-gate.jsonl")
    yield root
    kg_store.reset()


class Djev:
    """Stands in for the djev server: answers one `choice` per question with
    the probabilities it is given, and records what it was asked."""

    def __init__(self, probs=None, fail=False, mass=0.95):
        self.probs, self.fail, self.mass, self.calls = probs, fail, mass, []

    def __call__(self, state, questions, **kw):
        self.calls.append({"state": state, "questions": questions, **kw})
        if self.fail:
            return None
        payload = {
            "answers": {q: {"type": "choice", "choice": max(self.probs, key=self.probs.get),
                            "confidence": max(self.probs.values()),
                            "probabilities": dict(self.probs)} for q in questions},
            "diagnostics": {"questions": {q: {"label_mass": self.mass, "argmax_is_label": True}
                                          for q in questions}},
        }
        return djev._build(payload, 12.0, None, kw.get("seam", ""))


def _arm(monkeypatch, mode, fake):
    monkeypatch.setenv(gate.MODE_ENV, mode)
    monkeypatch.setattr(djev, "ask_sync", fake)
    return fake


def _add(fact, **extra):
    return facts._fact_add({"entity": ENTITY, "category": CAT, "fact": fact, **extra})


def _file(root):
    return root / ENTITY / f"{ENTITY}-{CAT}.md"


def _file_facts(root):
    fm = yaml.safe_load(_file(root).read_text(encoding="utf-8").split("---")[1])
    return fm["facts"]


def _rows():
    return kg_store.store().facts_idx.for_entity(ENTITY, include_expired=True)


RESTATED = {"different": 0.02, "restated": 0.95, "superseded": 0.03}
SUPERSEDED = {"different": 0.10, "restated": 0.20, "superseded": 0.70}
DIFFERENT = {"different": 0.97, "restated": 0.02, "superseded": 0.01}


# ── clause 1: one question, and the result names the verdict ────────────────

def test_one_question_about_the_closest_active_fact_and_the_verdict_is_named(tree, monkeypatch):
    assert _add(OLD)["verdict"] == "add"           # nothing to compare against: no call
    assert _add(OTHER)["verdict"] == "add"
    fake = _arm(monkeypatch, "on", Djev(DIFFERENT))
    r = _add(PARAPHRASE)
    assert r["success"] and r["verdict"] == "add", r
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert list(call["questions"]) == ["c0"]
    # The candidate is the lexically closest active fact in this category.
    assert OLD in call["state"] and OTHER not in call["state"]
    assert PARAPHRASE in call["state"]
    assert list(call["questions"]["c0"]["criteria"]) == ["different", "restated", "superseded"]

    _arm(monkeypatch, "on", Djev(RESTATED))
    assert _add(PARAPHRASE + " again")["verdict"] == "noop"


def test_a_fact_in_another_category_is_never_a_candidate(tree, monkeypatch):
    facts._fact_add({"entity": ENTITY, "category": "event", "fact": OLD})
    fake = _arm(monkeypatch, "on", Djev(RESTATED))
    r = _add(PARAPHRASE)
    assert r["verdict"] == "add" and fake.calls == []


# ── clause 2: noop writes nothing and still succeeds ────────────────────────

def test_noop_writes_nothing_and_returns_success(tree, monkeypatch):
    _add(OLD)
    before_bytes = _file(tree).read_bytes()
    before_rows = len(_rows())
    _arm(monkeypatch, "on", Djev(RESTATED))
    r = _add(PARAPHRASE)
    assert r["success"] is True and r["skipped"] is True and r["verdict"] == "noop", r
    assert r["restates"]["fact"] == OLD
    assert _file(tree).read_bytes() == before_bytes
    assert len(_rows()) == before_rows
    logged = [json.loads(l) for l in paths.FACT_WRITE_GATE_LOG.read_text().splitlines()]
    assert logged[-1]["applied"] == "noop" and logged[-1]["fact"] == PARAPHRASE


# ── clause 3: update supersedes exactly the one named fact ──────────────────

def test_update_appends_and_expires_exactly_the_named_fact(tree, monkeypatch):
    _add(OLD)
    _add(OTHER)
    _add("stream_chat omits tools from the request when the tools list is empty")
    _arm(monkeypatch, "on", Djev(SUPERSEDED))
    r = _add(RICHER)
    assert r["success"] and r["verdict"] == "update" and not r["skipped"], r
    assert r["superseded"]["fact"] == OLD
    by_text = {f["fact"]: f for f in _file_facts(tree)}
    assert by_text[OLD]["expired_at"], "the superseded fact is expired, not deleted"
    assert by_text[RICHER]["expired_at"] is None
    for text, f in by_text.items():
        if text != OLD:
            assert f["expired_at"] is None and f.get("invalid_at") is None, text
    rows = {row["fact"]: row for row in _rows()}
    assert set(rows) == set(by_text)                 # nothing removed from the index
    assert rows[OLD]["expired_at"] and not rows[OTHER]["expired_at"]


def test_update_needs_the_new_fact_to_contain_the_old_one(tree, monkeypatch):
    """djev's superseded vote alone never expires a fact: a paraphrase that
    drops a word of the old one (here its number) is ADD, both kept."""
    _add("Claude Code version v2.1.143 was released on 2026-05-16")
    _arm(monkeypatch, "on", Djev(SUPERSEDED))
    r = _add("Claude Code version v2.1.143 was released on 2026-07-06 to everyone")
    assert r["verdict"] == "add", r
    assert all(f["expired_at"] is None for f in _file_facts(tree))


def test_noop_mode_never_expires_and_shadow_mode_never_skips(tree, monkeypatch):
    _add(OLD)
    _arm(monkeypatch, "noop", Djev(SUPERSEDED))
    assert _add(RICHER)["verdict"] == "add"
    assert all(f["expired_at"] is None for f in _file_facts(tree))
    _arm(monkeypatch, "shadow", Djev(RESTATED))
    assert _add(PARAPHRASE)["verdict"] == "add"
    assert PARAPHRASE in [f["fact"] for f in _file_facts(tree)]
    logged = [json.loads(l) for l in paths.FACT_WRITE_GATE_LOG.read_text().splitlines()]
    assert [(r["mode"], r["verdict"], r["applied"]) for r in logged] == [
        ("noop", "update", "add"), ("shadow", "noop", "add")]


# ── the switch ──────────────────────────────────────────────────────────────

def test_off_is_the_default_and_asks_nothing(tree, monkeypatch):
    # The CODE default: no env, no config key. The live config ships `noop`,
    # which is the next test's business, so hide it here.
    import app.config
    monkeypatch.delenv(gate.MODE_ENV, raising=False)
    monkeypatch.setattr(app.config, "CONFIG", {})
    fake = Djev(RESTATED)
    monkeypatch.setattr(djev, "ask_sync", fake)
    _add(OLD)
    assert _add(PARAPHRASE)["verdict"] == "add"
    assert fake.calls == []


def test_config_ships_noop_and_an_unknown_mode_reads_off(monkeypatch):
    # `noop` is the measured-safe mode (76/77 NOOPs right on 400 held-out
    # writes); `on` also expires facts and had 3 samples — not shipped (#1487).
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    assert cfg["knowledge_graph"]["write_gate"]["mode"] == "noop"
    monkeypatch.setenv(gate.MODE_ENV, "yes-please")
    assert gate.mode() == "off"


def test_a_caller_can_opt_out_but_not_in(tree, monkeypatch):
    _add(OLD)
    fake = _arm(monkeypatch, "on", Djev(RESTATED))
    assert _add(PARAPHRASE, write_gate="off")["verdict"] == "add"
    assert fake.calls == []
    monkeypatch.setenv(gate.MODE_ENV, "off")
    assert _add(PARAPHRASE + " again", write_gate="on")["verdict"] == "add"
    assert fake.calls == []


# ── the pure decision ───────────────────────────────────────────────────────

def _ans(probs, mass=0.9):
    return {"c0": {"probabilities": probs, "label_mass": mass}}


def test_verdict_from_thresholds_and_trust_floor():
    cands = [{"fact": OLD, "id": "stat-001"}]
    assert gate.verdict_from(_ans(RESTATED), cands, PARAPHRASE)[0] == "noop"
    assert gate.verdict_from(_ans(SUPERSEDED), cands, RICHER)[0] == "update"
    assert gate.verdict_from(_ans(SUPERSEDED), cands, PARAPHRASE)[0] == "add"   # not contained
    assert gate.verdict_from(_ans(DIFFERENT), cands, RICHER)[0] == "add"
    # A low-mass answer is not trusted, whatever it says.
    assert gate.verdict_from(_ans(RESTATED, mass=0.1), cands, PARAPHRASE)[0] == "add"
    assert gate.verdict_from(_ans(RESTATED), cands, PARAPHRASE,
                             noop_threshold=None, update_threshold=None)[1] == "uncalibrated"


def test_contains_counts_numbers_and_negation():
    assert gate.contains("X ships in v2 and v3", "X ships in v2")
    assert not gate.contains("X ships in v2", "X ships in v2")            # says nothing more
    assert not gate.contains("released 2026-07-06 widely", "released 2026-05-16")
    # A negation is a word like any other: dropping it is dropping information.
    assert not gate.contains("Lloyd does use SDK hooks for control", "Lloyd does not use SDK hooks")


# ── the nightly extractor, which bypasses `_fact_add`, carries the same gate ─

def _load_extractor():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "fact_extractor_gate", ROOT / "scripts/memory/next-gen-memory/fact_extractor.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_extractor_holds_back_a_restatement_and_supersedes_in_place(tmp_path, monkeypatch):
    fx = _load_extractor()
    root = tmp_path / "facts"
    root.mkdir()
    kg_store.configure(tmp_path / "kg.sqlite")
    try:
        monkeypatch.setattr(fx, "FACTS_DIR", root)
        monkeypatch.setattr(paths, "FACT_WRITE_GATE_LOG", tmp_path / "gate.jsonl")
        e = fx.FactExtractor()
        e.facts_dir = root
        f = lambda t: {"fact": t, "confidence": 0.9, "category": CAT}  # noqa: E731
        e.write_fact_file(ENTITY, CAT, {"facts": [f(OLD), f(OTHER)]})
        path = root / ENTITY / f"{ENTITY}-{CAT}.md"

        _arm(monkeypatch, "on", Djev(RESTATED))
        e.write_fact_file(ENTITY, CAT, {"facts": [f(PARAPHRASE)]})
        texts = [x["fact"] for x in yaml.safe_load(path.read_text().split("---")[1])["facts"]]
        assert PARAPHRASE not in texts and texts == [OLD, OTHER]

        _arm(monkeypatch, "on", Djev(SUPERSEDED))
        e.write_fact_file(ENTITY, CAT, {"facts": [f(RICHER)]})
        by = {x["fact"]: x for x in yaml.safe_load(path.read_text().split("---")[1])["facts"]}
        assert by[OLD]["expired_at"] and by[RICHER]["expired_at"] is None
        assert by[OTHER]["expired_at"] is None

        monkeypatch.setenv(gate.MODE_ENV, "off")
        e.write_fact_file(ENTITY, CAT, {"facts": [f(PARAPHRASE)]})
        assert PARAPHRASE in [x["fact"] for x in yaml.safe_load(path.read_text().split("---")[1])["facts"]]
    finally:
        kg_store.reset()


# ── #2167: the shipped prose reserves UPDATE; the sample it cites does not ───
#
# Two sentences used to leave the question open for a count to answer.
# `config.yaml`'s write_gate comment said `on` "stays off until `shadow`-style
# data shows supersedes are safe at n > 3", and this module's docstring asked
# whether a djev label may expire a fact at all as a question still on the
# table. Both invited a round to arm a fact-expiring capability on a log count,
# so both are replaced by a reservation with an owner (Alan) and a prerequisite
# (a measured LloydMemEval `knowledge_update` gain). The numbers the new prose
# quotes are checked against the log they cite and against the copy of that log
# committed to the vault at backlog/data/fact-write-gate.jsonl, so a pinned
# figure that outgrows its evidence is a red node, not a stale sentence.

#: config.yaml's replaced comment lines, verbatim, and the sentence they carry.
#: The fold below must FIND this sentence in the held bytes: an assertion that
#: the shipped file lacks it is worth nothing until the scan has hit it once.
PRE_FIX_CONFIG_BLOCK = (
    "  # writes) and never expires a fact. `on` stays off until `shadow`-style "
    "data\n  # shows supersedes are safe at n > 3. Cost: ~340 ms p50 djev per "
    "asked write,")
PRE_FIX_CONFIG_SENTENCE = ("`on` stays off until `shadow`-style data shows supersedes "
                           "are safe at n > 3")
#: The same for the docstring: the pre-fix wording, and the question it posed.
PRE_FIX_DOCSTRING_BLOCK = (
    "* ``noop`` — apply NOOP (nothing written), record UPDATE as ADD. The scope\n"
    "  call the item left to a person is whether a djev label may expire a fact at\n"
    "  all (#499 recorded `fact_entity_recall` 0.35 → 0.30 from retiring the wrong\n"
    "  copy), so NOOP — which destroys nothing — is its own step.")
PRE_FIX_DOCSTRING_SENTENCE = ("The scope call the item left to a person is whether a djev "
                              "label may expire a fact at all")

#: The log the prose cites, spelled as the clause spells it; where that log
#: lives on a running box; and the copy of its would-be-supersede rows
#: committed to the vault, which is what the quoted figure is re-derived from
#: (#2167 clause 6).
CITED_LOG_PATH = "_pipeline/vault-derived/fact-write-gate.jsonl"
LIVE_LOG = production_data_root() / "_pipeline" / "vault-derived" / "fact-write-gate.jsonl"
WITNESS = Path("backlog") / "data" / "fact-write-gate.jsonl"
#: What counts as a verdict's outcome being recorded: absent here, which is
#: precisely why no logged row can say whether expiring its fact was safe.
GROUND_TRUTH_KEYS = {"ground_truth", "label", "labels", "outcome", "expected",
                     "correct", "verdict_correct", "human_label", "reviewed"}


def _fold(lines) -> str:
    """Comment markers off, one space between the wrapped lines, one string.

    Both shipped sites wrap mid-sentence, so a line-by-line scan sees
    ``…stays off until `shadow`-style data`` on one line and ``shows supersedes
    are safe at n > 3.`` on the next and matches neither. Folding is what makes
    the absence assertions below assertions about sentences.
    """
    out = []
    for line in lines:
        text = line.strip()
        out.append(text[1:].strip() if text.startswith("#") else text)
    return " ".join(part for part in out if part)


def _write_gate_comment() -> str:
    """The comment block sitting directly above the `write_gate:` key, folded."""
    lines = (ROOT / "config.yaml").read_text(encoding="utf-8").splitlines()
    at = next(i for i, line in enumerate(lines) if line == "  write_gate:")
    start = at
    while start and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    assert start < at, "no comment block above `write_gate:` to grade"
    return _fold(lines[start:at])


def _config():
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


def _pinned_citation(block: str) -> tuple[int, datetime.date]:
    """The (count, as-of date) the comment block names for its cited log."""
    found = re.search(r"(\d[\d,]*)\s+`\"verdict\": \"update\"` rows in `"
                      + re.escape(CITED_LOG_PATH)
                      + r"` as of (\d{4}-\d{2}-\d{2})", block)
    assert found, f"the block cites no pinned count, path and as-of date:\n{block}"
    return int(found.group(1).replace(",", "")), datetime.date.fromisoformat(found.group(2))


def _witness_rows() -> list[dict]:
    """The committed witness rows, skipping by name if this box has no vault."""
    path = vault_root() / WITNESS
    require_live_data(path, "the committed write-gate witness", kind="file")
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── clauses 1 and 2: the count is gone, the reservation is stated ───────────

def test_no_line_of_config_leaves_update_arming_to_a_count():
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert [ln for ln in cfg.splitlines() if "n > 3" in ln] == []
    assert PRE_FIX_CONFIG_SENTENCE not in _write_gate_comment()
    # The control, so the two lines above cannot be a scan that matched nothing:
    # the same fold over the bytes that used to be shipped finds the sentence.
    pre_fix = _fold(PRE_FIX_CONFIG_BLOCK.splitlines())
    assert PRE_FIX_CONFIG_SENTENCE in pre_fix
    assert "n > 3" in pre_fix


def test_the_write_gate_comment_reserves_on_for_alan_and_for_a_measured_gain():
    block = _write_gate_comment()
    for words in ("UPDATE is never armed under #1487",
                  "`on` is RESERVED",
                  "explicit decision from Alan",
                  "LloydMemEval `knowledge_update` gain"):
        assert words in block, words
    # And who is actually standing between `mode: "noop"` and an expiring
    # write: the comment, because nothing else does (the next node checks).
    assert "no code guard" in block


# ── clause 3: the quoted count cannot rot ───────────────────────────────────

def test_the_quoted_supersede_count_is_at_most_what_the_live_log_holds():
    pinned, as_of = _pinned_citation(_write_gate_comment())
    require_live_data(LIVE_LOG, "the fact write gate's decision log", kind="file")
    logged = sum(1 for line in LIVE_LOG.read_text(encoding="utf-8").splitlines()
                 if '"verdict": "update"' in line)
    assert pinned <= logged, (
        f"config.yaml quotes {pinned} would-be supersedes but "
        f"{LIVE_LOG} holds {logged}: the prose number has outgrown its evidence")
    assert as_of <= datetime.date.today(), as_of


# The sweep script, from THIS checkout: inside a round's worktree ROOT is the round's own tree,
# the same retarget `tests/test_retention_sweep.py::_SWEEP_TREE` makes. The floor node below
# only execs it and asks it for constants — it never passes apply=True and never names the live
# journal as a target — so nothing there can reach production.
SWEEP = ROOT / "scripts" / "groundskeeper" / "retention-sweep.py"


def _sweep_store():
    """Load the sweep script (a hyphenated filename, so by path the way
    `tests/test_retention_sweep.py::_load` does) and hand back its module.

    Deliberately not `agent_mcp.fact_write_gate`: the store whose window is being measured must
    not be the thing that measures its own floor, and that module's `log_decision` appends to the
    very journal this node reads. The sweep module IS the file under test, and loading it is the
    point.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("_fact_write_gate_floor", SWEEP)
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    return rs


@pytest.mark.skipif(
    not LIVE_LOG.is_file(),
    reason="the supersede-count floor is a property of the live journal",
)
def test_the_fold_keeps_the_pinned_update_count_live_whatever_the_calendar(tmp_path):
    """#4206 clause 5: after a fold the live journal still holds at least the `"verdict":
    "update"` count this file's prose pins, plus the store's stated margin — HELD by the fold,
    not hoped for from the calendar.

    The node this replaces counted update rows inside the 30-day window and compared them to the
    pin, which passed only while recent update rows outnumbered it and went red (`1015 < 1019`)
    the day a hand-copied figure overtook them. The fold now parses the pin out of
    `config.yaml`'s `write_gate:` comment at run time and keeps the newest `pin + margin` update
    rows whatever their age, so the worst case is checked directly: a COPY of the live journal
    is folded as if the sweep ran 400 days after its newest row, when the window keeps nothing
    but that row. The live file is only read; the fold runs on the copy in `tmp_path`.
    """
    rs = _sweep_store()
    marker = rs.FACT_WRITE_GATE_UPDATE_VERDICT
    raw = LIVE_LOG.read_bytes()
    copy = tmp_path / "fact-write-gate.jsonl"
    copy.write_bytes(raw)

    newest = max((s for s in (rs._fact_write_gate_seconds(ln) for ln in raw.splitlines())
                  if s is not None), default=None)
    assert newest is not None, "the live journal holds no parseable `ts` to age a fold against"
    pinned, _as_of = _pinned_citation(_write_gate_comment())
    assert rs._fact_write_gate_pinned_count(ROOT / "config.yaml") == pinned, (
        "the sweep parses a different pin out of config.yaml than this file grades")

    total = raw.count(marker.encode("utf-8"))
    out = rs.sweep_fact_write_gate(True, newest + 400 * 86400, journal=copy,
                                   pin_config=ROOT / "config.yaml")
    assert out["refused"] is None, out
    kept = copy.read_bytes().count(marker.encode("utf-8"))
    assert kept == out["kept_update"] == min(total, pinned + rs.FACT_WRITE_GATE_PIN_MARGIN), (
        kept, out["kept_update"], total)
    assert kept >= pinned, (
        f"a fold left {kept} of the {total} `{marker}` rows live, under the {pinned} the "
        f"write_gate comment pins: #2225's failure — a fold that moves rows a reader is about "
        f"to count silently zeroes the store it exists to bound")


def test_the_quoted_count_is_re_derivable_from_the_committed_witness():
    pinned, as_of = _pinned_citation(_write_gate_comment())
    rows = _witness_rows()
    assert len(rows) == pinned, (
        f"`wc -l < {WITNESS}` is {len(rows)}, config.yaml quotes {pinned}")
    assert all(r["verdict"] == "update" for r in rows)
    assert all(r["ts"][:10] <= as_of.isoformat() for r in rows)
    # The three claims the new sentence makes about that sample, checked in it:
    # every row is a `noop` row, `noop` applied each one as ADD, and no row
    # records an outcome — which is the whole reason the count is not
    # authorizing. `applied` is the field an expiry would have landed in.
    assert all(r["mode"] == "noop" for r in rows)
    assert all(r["applied"] == "add" for r in rows)
    keys = set().union(*(set(r) for r in rows))
    assert not (keys & GROUND_TRUTH_KEYS), sorted(keys & GROUND_TRUTH_KEYS)


def test_the_witness_guard_skips_by_name_rather_than_failing_on_a_missing_vault(tmp_path,
                                                                                 monkeypatch):
    # `tests/_live_data.py`: an absent live root is a property of the machine,
    # so the skip names it; a present-but-wrong thing still fails. Proved by
    # moving the vault elsewhere, not by asserting an absence.
    monkeypatch.setenv("LLOYD_OBSIDIAN_VAULT", str(tmp_path))
    with pytest.raises(pytest.skip.Exception, match="committed write-gate witness"):
        _witness_rows()


# ── clause 4: the docstring reserves it too, instead of asking ──────────────

def test_the_module_docstring_records_the_scope_call_as_reserved_not_open():
    doc = _fold((gate.__doc__ or "").splitlines())
    assert PRE_FIX_DOCSTRING_SENTENCE not in doc
    assert PRE_FIX_DOCSTRING_SENTENCE in _fold(PRE_FIX_DOCSTRING_BLOCK.splitlines())
    for words in ("RESERVED, not open",
                  "explicit decision from Alan",
                  "LloydMemEval `knowledge_update` gain",
                  "no ground-truth field"):
        assert words in doc, words


# ── clause 5: prose only — no mode, no threshold, no branch moved ───────────

def test_the_change_moved_no_mode_no_threshold_and_no_branch():
    assert _config()["knowledge_graph"]["write_gate"]["mode"] == "noop"
    assert gate.MODES == ("off", "shadow", "noop", "on")
    assert (gate.SHORTLIST_FLOOR, gate.SHORTLIST_K) == (0.30, 1)
    assert (gate.NOOP_THRESHOLD, gate.UPDATE_THRESHOLD, gate.LABEL_MASS_FLOOR) == \
        (0.8, 0.3, 0.3)
    assert (gate.FACT_CHARS, gate.TIMEOUT_S) == (400, 3.0)
    gate_write = inspect.getsource(gate.gate_write)
    assert 'if m == "shadow" or (m == "noop" and took == "update"):' in gate_write
    assert 'target["expired_at"]' in gate_write
    assert 'raw if raw in MODES else "off"' in inspect.getsource(gate.mode)


def test_no_code_refuses_on_so_the_reservation_really_is_prose(monkeypatch):
    # The comment's sharpest claim is behavioural: mode() would arm `on` today
    # if the env said so. If a later round adds a guard, this node is the one
    # that says the prose may now say something weaker.
    monkeypatch.setenv(gate.MODE_ENV, "on")
    assert gate.mode() == "on"


# ── #2441: the n = 60 hand-labelled UPDATE sample, and the note that carries it ─
#
# #2344 left one thing owed to a round that no round could do with a log count:
# sixty hand-labelled E/S/P/D UPDATE verdicts, scored into a false-supersede CI,
# beside the 2026-09-25 baselines. The result is prose
# (`eval/measurements/fact-write-gate-2026-10-08.md`), and prose about a ship bar
# is exactly the kind that outlives its evidence, so every figure the note prints
# is checked here against bytes this repo now carries: the 60 sampled rows, their
# labels, the seed and window of the draw, and the 160 calibration `new_hash`
# values the overlap is computed against. Two of these nodes cross a real process
# boundary rather than re-reading a constant: one runs the shipped scorer
# (`eval/run_fact_write_gate_eval.py score`) as a subprocess over the committed
# bytes and demands that the note quote its output, and one re-derives the note's
# overlap count through `app.kg_store.text_hash`, the store's own key function.
#
# What stays out of reach of a gate: measurement (b) of two — a paired LloydMemEval
# `knowledge_update` gain — which no number in this file is evidence for, and
# Alan's ship decision. The labeler question this block used to name as owed was
# RULED on 2026-10-11 (#2441's `owed_settled` entry 1: an agent reader's labels
# count as measurement (a)'s evidence provisionally and are not hand labels), #2556
# recorded the ruling in the note, and the #2556 nodes at the foot of this file pin
# it. What is still owed there is Alan's spot-check at ship time, which no round may
# take or simulate.

#: The note, its committed sample directory, and the note it supplements.
NOTE_2441 = ROOT / "eval" / "measurements" / "fact-write-gate-2026-10-08.md"
SAMPLE_2441 = ROOT / "eval" / "measurements" / "fact-write-gate-2026-10-08"
BASELINE_NOTE = ROOT / "eval" / "measurements" / "fact-write-gate-2026-09-25.md"
#: The one line per row the scorer consumes: `<row> <E|S|P|D>`.
LABELS_2441 = SAMPLE_2441 / "labels.txt"
#: Seed drawn from the item id, so a re-draw is never mistaken for a tuning.
SEED_2441 = 2441


def _note2441() -> str:
    assert NOTE_2441.is_file(), f"{NOTE_2441} is the measurement note #2441 exists to write"
    return NOTE_2441.read_text(encoding="utf-8")


def _prose(text: str) -> str:
    """One whitespace, so a claim wrapped across two source lines is still one
    sentence to match. Every phrase asserted below is matched through this."""
    return " ".join(text.split())


def _sample2441() -> list[dict]:
    path = SAMPLE_2441 / "decisions.jsonl"
    assert path.is_file(), f"the sampled rows behind the note ({path}) are not in the tree"
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _labels2441() -> dict[int, str]:
    """The same shape `run_fact_write_gate_eval._labels` reads. The authority for
    what these labels score is the subprocess node, which runs that parser."""
    out = {}
    for line in LABELS_2441.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in "ESPD":
            out[int(parts[0])] = parts[1]
    return out


def _sample_meta() -> dict:
    """The one line recording how the committed draw was taken. `.jsonl`, because
    `.gitignore:42` ignores `*.json` repo-wide except for named negations, and a
    witness written as `.json` would never have been committed at all."""
    return json.loads((SAMPLE_2441 / "sample.jsonl").read_text(encoding="utf-8"))


def _calibration() -> tuple[dict, list[str]]:
    """`(<header>, the new_hash values>`), one hash per line so the 160 is also a
    line count of the committed bytes."""
    recs = [json.loads(line) for line in
            (SAMPLE_2441 / "calibration-new-hashes.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return recs[0]["_header"], [r["new_hash"] for r in recs[1:]]


def _stated_n(text: str) -> int:
    """The largest `n = <int>` the note states — the sample size it claims."""
    found = [int(m) for m in re.findall(r"\bn = (\d+)", text)]
    assert found, "the note states no `n = <count>`"
    return max(found)


#: `k/n [= p] … [lo, hi]` on one line: the note's printed proportion and the
#: interval printed beside it. Lazy gap so each `k/n` binds to its OWN bracket,
#: which matters on the table row carrying both this note's and the baseline's.
_KN_INTERVAL = re.compile(r"(\d+)/(\d+)(?:\s*=\s*[\d.]+)?[^\[\n]{0,40}?"
                          r"\[(\d\.\d{1,3}),\s*(\d\.\d{1,3})\]")
#: … and the prose form that cites only the bound the ship decision weighs.
_UPPER_BOUND = re.compile(r"(\d+)/(\d+)[^\[\n]{0,60}?Wilson upper bound (\d\.\d{1,3})")
#: Half a millipoint: the note prints three decimals, so anything looser than the
#: rounding itself is a different interval.
_CI_TOL = 5e-4


def _interval_problems(text: str) -> list[str]:
    """Every printed interval in `text` that `eval.stats.wilson_ci` did not print."""
    from eval.stats import wilson_ci
    bad = []
    for line in text.splitlines():
        for k, n, lo, hi in _KN_INTERVAL.findall(line):
            k, n = int(k), int(n)
            if n == 0 or k > n:
                bad.append(f"{line.strip()}: {k}/{n} is not a proportion")
                continue
            wlo, whi = wilson_ci(k, n)
            if abs(float(lo) - wlo) > _CI_TOL or abs(float(hi) - whi) > _CI_TOL:
                bad.append(f"{line.strip()}: printed [{lo}, {hi}] but "
                           f"wilson_ci({k}, {n}) = ({wlo:.3f}, {whi:.3f})")
        for k, n, hi in _UPPER_BOUND.findall(line):
            k, n = int(k), int(n)
            if n == 0 or k > n:
                bad.append(f"{line.strip()}: {k}/{n} is not a proportion")
                continue
            wlo, whi = wilson_ci(k, n)
            if abs(float(hi) - whi) > _CI_TOL:
                bad.append(f"{line.strip()}: upper bound {hi} but "
                           f"wilson_ci({k}, {n})[1] = {whi:.3f}")
    return bad


#: "this note/CI/sample … clears/arms/authorises … the bar/gate/mode", in that
#: order, in a sentence that does not negate it. The note has to say a great deal
#: about arming in order to say it does not authorize arming, so the shape that
#: is actually dangerous is an affirmative clause with the note as its subject.
_ARMING_CLAIM = re.compile(
    r"(?:this|these)\s+(?:note|ci|sample|measurement|numbers?)|the\s+ci",
    re.I)

#: … and the dangerous predicate, as whole words. "arming" is an OBJECT word
#: ("clears the arming bar"), never a verb here, or every honest sentence that
#: names the bar reads as a claim to have crossed it.
_ARMING_TAIL = re.compile(
    r"[^.!?\n]{0,50}?\b(?:clears?|arms|armed|authoriz\w*|justif\w*|satisfies?|meets?)\b"
    r"[^.!?\n]{0,50}?(?:arming|bar|gate|mode|threshold)", re.I)
_NEGATION = re.compile(r"\b(?:not|never|nor|nothing|without)\b", re.I)


def _affirmative_arming_claims(text: str) -> list[str]:
    """Every sentence that credits the note/CI/sample with clearing the bar.

    The note must name the bar to explain why it does not clear it, so the shape
    worth refusing is an AFFIRMATIVE clause with the note as its subject and an
    un-negated clearing verb in front of an arming object.
    """
    out = []
    # `.**` ends a bolded lead-in, so the split swallows trailing stars too.
    for chunk in re.split(r"(?<=[.!])\*{0,2}\s+|\n", text):
        if _NEGATION.search(chunk) or not _ARMING_CLAIM.search(chunk):
            continue
        tail = chunk[_ARMING_CLAIM.search(chunk).end():]
        if _ARMING_TAIL.search(tail):
            out.append(" ".join(chunk.split()))
    return out


# ── clause 1: the note states n, the labeler, the seed, the window, the path ──

def test_the_2441_note_states_n_the_labeler_the_seed_the_window_and_the_labels():
    note = _prose(_note2441())
    # Dated later than the note it supplements, by its own filename and in body.
    assert NOTE_2441.name > "fact-write-gate-2026-09-25.md", NOTE_2441.name
    assert datetime.date.fromisoformat(
        re.search(r"fact-write-gate-(\d{4}-\d{2}-\d{2})", NOTE_2441.name).group(1)) \
        > datetime.date(2026, 9, 25)
    assert _stated_n(note) >= 60, _stated_n(note)
    # The control for that parse: the same reader reading a smaller n says so.
    assert _stated_n("scored at **n = 12** beside n = 3") == 12
    # Seed, and the seed the committed draw actually carries, are the same number.
    assert f"seed {SEED_2441}" in note, note[:400]
    assert _sample_meta()["seed"] == SEED_2441
    # The window sampled, stated as a range and matching the committed rows.
    assert "2026-09-26 to 2026-10-08" in note
    assert _sample_meta()["frame_window"] == ["2026-09-26", "2026-10-08"]
    # The labeler, by name, and named as not djev.
    assert "Lloyd labelled this sample" in note
    assert "SM_20261008_220449" in note
    assert "djev as labeler because djev is the system under test" in note
    # The label file it was scored from, and the committed copy of those bytes.
    assert "~/lloyd-data/eval/2441/labels.txt" in note
    assert "eval/measurements/fact-write-gate-2026-10-08/labels.txt" in note
    for name, sha in _sample_meta()["sha256"].items():
        assert sha in note, (name, sha)


def test_the_committed_sample_is_the_size_the_note_claims_and_every_row_is_labelled():
    # The note's `n` is a claim about bytes in this repo, not about prose: a row
    # dropped from the extract, or left unlabelled, moves n and reddens this.
    rows, labels = _sample2441(), _labels2441()
    assert len(rows) == _sample_meta()["n"] == _stated_n(_prose(_note2441())) >= 60
    assert sorted(labels) == sorted(r["row"] for r in rows) == list(range(len(rows)))
    assert set(labels.values()) <= set("ESPD")
    # Every row is the shape the label is asked about: a new fact and an existing
    # one it would have superseded, from the log's own `target`/`candidates`.
    assert all(r["verdict"] == "update" and r["fact"] and r["target"]["fact"] for r in rows)
    assert all(r["fact"] != r["target"]["fact"] for r in rows)
    assert len({r["new_hash"] for r in rows}) == len(rows), "the sample holds a repeat row"
    # And the committed bytes are the bytes the note says it scored.
    import hashlib
    for name, sha in _sample_meta()["sha256"].items():
        assert hashlib.sha256((SAMPLE_2441 / name).read_bytes()).hexdigest().startswith(sha)


# ── clause 2: every printed interval is the one eval.stats.wilson_ci prints ───

def test_every_wilson_interval_the_note_prints_is_the_one_eval_stats_prints():
    note = _note2441()
    # Both named measurements are there, as k/n plus an interval, before the scan.
    # In the fenced block the labels read as the scorer prints them; in the table
    # the same two measurements carry a pipe-escaped label and a bolder value, so
    # the separator between label and number is matched loosely on purpose.
    scored = re.findall(r"(UPDATE safe \(E\|P\)|false supersede \(S\|D\))"
                        r"[^\d\n]{1,10}(\d+/\d+) = (\d\.\d{3}) \[(\d\.\d{3}), (\d\.\d{3})\]",
                        note)
    assert {m[0] for m in scored} == {"UPDATE safe (E|P)", "false supersede (S|D)"}, scored
    assert not _interval_problems(note), _interval_problems(note)
    # The scan is an instrument, not a shrug: it fires on a bound that moved.
    assert _interval_problems("UPDATE safe (E|P):      60/60 = 1.000 [0.940, 0.999]")
    assert _interval_problems("false supersede (S|D):  0/60 = 0.000 [0.000, 0.160]")
    assert _interval_problems("the old figure was 0/12, Wilson upper bound 0.281")
    assert not _interval_problems("UPDATE safe (E|P):      60/60 = 1.000 [0.940, 1.000]")


def test_the_note_numbers_are_what_the_shipped_scorer_prints_over_the_committed_bytes():
    """The seam: `eval/run_fact_write_gate_eval.py score` runs as a subprocess over
    the committed extract, and the note has to quote its output line for line. The
    CIs in the note are therefore the scorer's, not the note author's arithmetic."""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "eval" / "run_fact_write_gate_eval.py"), "score",
         "--decisions", str(SAMPLE_2441 / "decisions.jsonl"),
         "--labels", str(LABELS_2441)],
        capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-800:]
    printed = {}
    for label in ("UPDATE safe (E|P):", "false supersede (S|D):"):
        line = next((ln for ln in proc.stdout.splitlines() if ln.startswith(label)), None)
        assert line, f"{label!r} missing from:\n{proc.stdout}"
        quoted = next((ln for ln in _note2441().splitlines() if ln.startswith(label)), None)
        assert quoted, f"the note quotes no {label!r} line"
        printed[label] = " ".join(line.split())
        assert " ".join(quoted.split()) == printed[label], (quoted, line)
    # And the scorer's numerator and denominator are the labels' own tally, so the
    # line the note quotes is a reading of these bytes, not a pasted number.
    labels = _labels2441()
    n = len(labels)
    safe = sum(1 for lab in labels.values() if lab in "EP")
    false_sup = sum(1 for lab in labels.values() if lab in "SD")
    assert f" {safe}/{n} = " in printed["UPDATE safe (E|P):"], (safe, n, printed)
    assert f" {false_sup}/{n} = " in printed["false supersede (S|D):"], (false_sup, n, printed)
    assert {k: sum(1 for lab in labels.values() if lab == k) for k in "ESPD"} \
        == {"E": 5, "S": 0, "P": 55, "D": 0}, labels
    assert "**55 P, 5 E, 0 S, 0 D.**" in _prose(_note2441())


# ── clause 3: labels from log rows (no replay), and the calibration overlap ───

def test_the_note_records_that_the_labels_came_from_log_rows_so_no_replay_ran():
    prose = _prose(_note2441())
    for phrase in ("the gate log's own `fact`", "`target.fact` / `candidates[0].fact`",
                   "no replay and no `.backup` store copy were needed",
                   "`cmd_score` opens only `--decisions` and `--labels`",
                   "which only `replay` reaches"):
        assert phrase in prose, phrase
    # The claim that djev was asked nothing is a claim about the rows, checked:
    # the frame is every row the gate asked, so an un-asked row could not carry
    # a verdict at all — and the note says so rather than leaving it implied.
    assert all(r["asked"] for r in _sample2441())
    assert "djev was not asked a single question for this note" in prose


def test_the_stated_calibration_overlap_is_re_derivable_from_the_committed_bytes():
    """The note's overlap figure recomputed through `app.kg_store.text_hash` — the
    store's own key — over the committed rows against the committed calibration
    hashes. A sample drawn off the set the cutoffs were tuned on is not held out,
    so the figure the note quotes has to survive being re-derived."""
    cal, hashes = _calibration()
    assert len(hashes) == len(set(hashes)) == cal["n_distinct_new_hash"] == 160, cal
    assert cal["source"] == "~/lloyd-data/eval/1487/pairs.json" and cal["field"] == "new_hash"
    rows = _sample2441()
    known = set(hashes)
    overlap = {r["row"] for r in rows if kg_store.text_hash(r["fact"]) in known}
    assert overlap == {r["row"] for r in rows if r["in_calibration"]}
    assert overlap == set(_sample_meta()["calibration_overlap_rows"])
    found = re.search(r"\*\*(\d+) of the (\d+)\*\* sampled new facts", _note2441())
    assert found, "the note states no `**N of the M** sampled new facts` overlap"
    assert (int(found.group(1)), int(found.group(2))) == (len(overlap), len(rows)), found.groups()
    assert cal["hash_function"].startswith("app.kg_store.text_hash"), cal["hash_function"]


# ── clause 4: both 09-25 baselines, quoted as they read there today ───────────

def test_the_note_sits_beside_both_09_25_baselines_quoted_as_they_read_there():
    prose, baseline = _prose(_note2441()), _prose(BASELINE_NOTE.read_text(encoding="utf-8"))
    # Quoted here…
    assert "0/12, Wilson upper bound 0.243" in prose
    assert "3/3 [0.438, 1.0]" in prose
    # …and quoted the way the 09-25 note actually writes them, so the "as they read
    # today" half of the clause is checked against the source rather than memory.
    assert "0/12, Wilson upper bound 0.243" in baseline
    assert "([0.438, 1.0])" in baseline
    # The two are different measurements, and the note says so instead of merging
    # them into one "n=12 UPDATE-safe" figure that was never taken.
    assert "they are not the same\n" in _note2441() or "they are not the same measurement" in prose
    for words in ("neither is replaced by the row above it", "this note supplements both"):
        assert words in prose, words
    assert "0.243 at n=12 becomes 0.060 at n = 60" in prose


# ── clause 5: the close names measurement (b) and authorizes nothing ─────────

def test_the_close_completes_measurement_a_only_and_names_the_untaken_measurement_b():
    prose = _prose(_note2441())
    assert "## What this does and does not authorize" in prose
    assert "**two measurements plus a" in prose and "decision**" in prose
    assert "completes measurement (a) only" in prose
    for words in ("eval/fact_write_gate_snapshot.py", "run_memory_eval.py --fact-snapshot",
                  "`knowledge_update`", "Alan's explicit ship decision", "**not taken**"):
        assert words in prose, words
    # The half the CI cannot do: a clean interval at n = 60 still says nothing
    # about (b), and the note is required to say that out loud.
    assert "no paired run is on record" in prose
    # And the fence is still standing where the note says it is: no config value
    # moved, and the round-facing refusal is a real one.
    assert _config()["knowledge_graph"]["write_gate"]["mode"] == "noop"
    assert "test_a_round_cannot_arm_the_fact_write_gate" in prose


def test_the_note_arming_scan_fires_only_on_an_affirmative_claim():
    note = _note2441()
    assert not _affirmative_arming_claims(note), _affirmative_arming_claims(note)
    # The control, or the scan above is a scan that matches nothing.
    assert _affirmative_arming_claims("This CI now clears the arming bar for the gate.")
    assert _affirmative_arming_claims("The CI satisfies the bar.")
    # Negated, the same shape is exactly what the note is allowed to say.
    assert not _affirmative_arming_claims("This note does not authorize flipping the mode.")


# ── #2556: the 2026-10-11 labeler ruling, recorded in the note it rules on ────
#
# #2441 left two things owed to a reader that is not a round, and owed-check ruled
# both on 2026-10-11 (vault `backlog/2441-*.md`, `owed_settled` entries 1 and 3,
# `follow_up: 2556`): a Lloyd-agent reader's labels count as measurement (a)'s
# evidence PROVISIONALLY and are not hand labels — bound (i) of that ruling is that
# the note may never be quoted as Alan's labels or as a human-labelled CI — and no
# recurring re-score is warranted. The note recorded neither. Worse, its title and
# the close's **(a)** bullet both called these 60 labels hand-labelled, which is the
# quotation bound (i) forbids: a reader who quoted the note without reaching "Who
# labelled" would have carried a human-labelled CI into the ship decision. So the
# nodes below pin the ruling to the sentence that carries it, and pin the ruling's
# own bound to the committed labels — the E-row indices Alan is to spot-check come
# out of `labels.txt`, not out of the prose that names them.
#
# What these nodes deliberately do NOT do: take the ship decision, or pretend the
# spot-check ran. Every clause here is a claim about what the note says, plus one
# claim about the labels file, and the arming scan above still has to stay green
# over the new sentences.

#: The paragraph #2556 removed, byte for byte as #2441 shipped it at 50bba19b. The
#: control that makes "the owed sentence is gone" below a finding rather than a
#: scan over text that never carried it.
PRE_RULING_WHO_LABELLED = """That does not settle the harder half of the clause, which #2441 leaves owed:
whether a Lloyd-agent reader is the reader the bar demands, or whether the sample
has to be Alan's. If the ruling comes back "Alan's", the rows are committed, the
label format is one line per row, and the label file is the thing to over-label —
the sample does not have to be drawn again."""

#: … and the close's **(a)** bullet as it shipped, which said bar (a) was "taken".
PRE_RULING_BULLET_A = """- **(a)** a false-supersede CI over >= 60 hand-labelled UPDATE verdicts — **taken
  by this note**: 0/60 = 0.000 [0.000, 0.060]."""

_WHO_LABELLED = re.compile(r"^## Who labelled\n(.*?)(?=^## )", re.M | re.S)
_BULLET_A = re.compile(r"^- \*\*\(a\)\*\*(.*?)(?=^- \*\*\(b\)\*\*)", re.M | re.S)


def _who_labelled(text: str) -> str:
    """The body of the '## Who labelled' section — the one section #2556 rewrites,
    so clauses 1, 2 and 4 are graded against the section that carries the ruling
    and not against a matching sentence parked somewhere else in the note."""
    found = _WHO_LABELLED.search(text)
    assert found, "the note has no '## Who labelled' section to record a ruling in"
    return _prose(found.group(1))


def _bullet_a(text: str) -> str:
    """The close's **(a)** bullet: the words a reader quotes when they quote the bar
    as satisfied. That the extraction finds it at all is shown by the control in the
    clause 3 node, which reads this same extractor over the shipped bullet."""
    found = _BULLET_A.search(text)
    assert found, "the note's close has no '- **(a)**' bullet to qualify"
    return _prose(found.group(1))


# ── clause 1: the labeler is ruled, and what was ruled is provisional ────────

def test_the_note_records_the_ruling_that_agent_labels_are_provisional_evidence():
    """Clause 1: 'Who labelled' no longer leaves the labeler owed, and says instead
    that an agent reader's labels count as measurement (a)'s evidence, provisionally."""
    note = _note2441()
    who = _who_labelled(note)
    assert "which #2441 leaves owed" not in _prose(note)
    assert "which #2441 leaves owed" in _prose(PRE_RULING_WHO_LABELLED)
    assert "Ruled on 2026-10-11" in who
    assert "COUNT as measurement (a)'s evidence, provisionally" in who
    assert "follow-up #2556" in who


# ── clause 2: not hand labels, and not quotable as one ───────────────────────

def test_the_note_withholds_the_hand_labelled_word_from_the_agent_labels():
    """Clause 2: bound (i) of the ruling — these labels are NOT hand labels, the
    bar's word is not satisfied by them, and the note may not be quoted as Alan's
    labels or as a human-labelled CI."""
    who = _who_labelled(_note2441())
    assert "They are not hand labels" in who
    assert 'The bar\'s word is "hand-labelled" and it is not satisfied by them' in who
    assert "may never be quoted as Alan's labels or as a human-labelled CI" in who
    # Control: the shipped section carried no such bound, so the three assertions
    # above are about the ruling and not about prose that was always there.
    assert "They are not hand labels" not in _prose(PRE_RULING_WHO_LABELLED)


# ── clause 3: title and **(a)** bullet stop asserting a hand-labelled sample ──

def test_the_title_and_the_measurement_a_bullet_no_longer_claim_hand_labels():
    """Clause 3: the two places a reader meets this note before 'Who labelled' — the
    title and the close's **(a)** bullet — cannot be read as claiming hand labels,
    while `_stated_n` still reads n = 60 off the note."""
    note = _note2441()
    title = note.splitlines()[0]
    assert not re.search(r"hand[- ]label", title, re.I), title
    assert "n = 60" in title, title
    a = _bullet_a(note)
    assert "agent-labelled, not hand-labelled" in a, a
    assert "provisional evidence toward (a)" in a, a
    assert "not (a) satisfied" in a, a
    assert "0/60 = 0.000 [0.000, 0.060]" in a, a
    assert "taken by this note" not in a
    # Controls: the ban bites on the shipped bullet, and the extractor found the
    # bullet it is quoting rather than matching an empty span.
    assert re.search(r"hand[- ]label", _prose(PRE_RULING_BULLET_A), re.I)
    assert "taken by this note" in _prose(PRE_RULING_BULLET_A)
    assert _stated_n(_prose(note)) == 60 == _sample_meta()["n"]


# ── clause 4: the ship-time guard, its indices read off the label file ────────

def test_the_note_records_the_ship_time_spot_check_and_the_no_redraw_bound():
    """Clause 4: the bounded guard that lets the provisional count stand — which
    rows Alan spot-checks at ship time, that he over-labels any line he rejects, and
    that the draw is never repeated. The five indices are checked against
    `labels.txt`, so the note cannot name a row that is not an E row."""
    who = _who_labelled(_note2441())
    assert "Alan spot-checks the committed labels" in who
    assert "over-labels any line he rejects" in who
    assert "The draw is never repeated" in who
    assert "one line per row" in who
    found = re.search(r"the 5 E rows \(0-indexed ([\d, ]+)\) plus (\d+) P rows", who)
    assert found, who
    assert [int(x) for x in found.group(1).split(",")] == [16, 37, 47, 50, 57]
    assert int(found.group(2)) == 10
    # …and those five ARE the E-labelled rows of the committed sample: the
    # spot-check list is a reading of labels.txt, not a list the prose invented.
    assert sorted(r for r, lab in _labels2441().items() if lab == "E") == \
        [16, 37, 47, 50, 57]


# ── clause 5: one re-score bundled with (b), and no recurring job ────────────

def test_the_note_rules_out_a_recurring_re_score_and_bundles_the_one_it_allows():
    """Clause 5: #2441's entry-3 ruling — no recurring re-score and no autonomy
    task, exactly one re-score bundled with the measurement-(b) run, an early one
    only if a labelled reader records an S or D row. That trigger is shown never to
    have fired over the committed sample, which is why the bound is a trigger and
    not a schedule."""
    prose = _prose(_note2441())
    assert "No recurring re-score is warranted" in prose
    assert "no autonomy task for one" in prose
    assert "exactly one re-score, bundled with the measurement-(b) run" in prose
    assert "an early one only if a labelled reader ever records an S or D row" in prose
    committed = _labels2441()
    assert sum(1 for lab in committed.values() if lab in "SD") == 0
    # Control for that zero: the same reader over one planted S row says one.
    assert sum(1 for lab in {**committed, 58: "S"}.values() if lab in "SD") == 1


# ───────────────────────────────────────────────────────── #2768 measurement (b) ──
# The paired `knowledge_update` gain bar (b) is stated in. The instrument existed
# (`eval/fact_write_gate_snapshot.py`, `run --fact-snapshot`) and had never been
# run, and two of its pieces had to be built before the bar could be measured:
# a targeted replay list (pinned in `tests/test_fact_write_gate_snapshot.py`) and
# a cross-artifact join, because the runner's only paired interval is arm-vs-arm
# inside one process, while a gate-mode pair is one arm across two processes.
MEAS_B = ROOT / "eval" / "measurements" / "fact-write-gate-b-2026-10-15.md"
DIR_B = ROOT / "eval" / "measurements" / "fact-write-gate-b-2026-10-15"
JOIN_B = DIR_B / "knowledge-update-join.jsonl"


def _leg(ids: list[str], correct: list[int], arm: str = "prefetch_rel") -> dict:
    return {"rows": [{"id": i, "arm": arm, "category": "knowledge_update",
                      "correct": c} for i, c in zip(ids, correct)]}


def test_the_join_pairs_two_artifacts_on_the_question_id():
    """The delta bar (b) is stated in cannot be computed by the runner as shipped.

    `run`'s `dev_comparisons` pair arms within one artifact and
    `eval/stats.paired_bootstrap_ci` takes two vectors over shared records;
    two `--fact-snapshot` legs are two artifacts, so the join lives here and names
    its own seed and resample count, which is what the note has to be able to say.
    """
    from eval import run_memory_eval as rme
    ids = [f"q{i}" for i in range(4)]
    res = rme.join_arms({"noop": _leg(ids, [1, 1, 0, 0]),
                         "on": _leg(ids, [1, 1, 1, 0])},
                        arm="prefetch_rel", metric="correct")
    assert res["n"] == 4
    assert res["diff"] == pytest.approx(0.25)
    assert res["flips_a_to_b"] == 1 and res["flips_b_to_a"] == 0
    assert res["ci"][0] <= 0.0 <= res["ci"][1]
    from eval import stats
    assert res["bootstrap"] == {"seed": stats.SEED, "n_resamples": stats.N_RESAMPLES,
                                "source": "eval.stats defaults (SEED/N_RESAMPLES)"}
    assert [r["id"] for r in res["per_question"]] == ids


def test_the_join_carries_a_string_shaped_fact_snapshot_through():
    """`run` writes `fact_snapshot` as the root PATH, not a dict.

    Reading it as one raises `AttributeError` on the first real artifact and never
    on a fixture that omits the field, so the join would have died on the first
    pair anyone ever tried to join.
    """
    from eval import run_memory_eval as rme
    leg = _leg(["q1", "q2"], [1, 0])
    leg["fact_snapshot"] = "/tmp/snapshots/noop"
    leg["facts_rank"] = {"configured": "relevance", "mismatch": []}
    res = rme.join_arms({"noop": leg, "on": _leg(["q1", "q2"], [1, 1])},
                        arm="prefetch_rel", metric="correct")
    assert res["provenance"]["noop"]["fact_snapshot"] == "/tmp/snapshots/noop"


def test_the_join_refuses_a_question_that_appears_twice_in_one_leg():
    """Pooling two arms of one question into a leg halves the variance for free.

    The interval that comes out is narrower than the 95% it claims and looks
    entirely reasonable, which is the worst way for a measurement to be wrong.
    """
    from eval import run_memory_eval as rme
    doubled = _leg(["q1", "q2"], [1, 0])
    doubled["rows"].append({"id": "q1", "arm": "prefetch_rel",
                            "category": "knowledge_update", "correct": 1})
    with pytest.raises(SystemExit) as exc:
        rme.join_arms({"noop": doubled, "on": _leg(["q1", "q2"], [1, 1])},
                      arm="prefetch_rel", metric="correct")
    assert "narrower" in str(exc.value)


def test_the_join_refuses_legs_that_scored_different_questions():
    from eval import run_memory_eval as rme
    with pytest.raises(SystemExit) as exc:
        rme.join_arms({"noop": _leg(["q1", "q2"], [1, 0]),
                       "on": _leg(["q1", "q3"], [1, 1])},
                      arm="prefetch_rel", metric="correct")
    assert "different question sets" in str(exc.value)


def test_dump_blocks_is_refused_for_a_leg_that_rendered_no_facts_block(capsys):
    """A dump written by a run with no prefetch arm would be an empty witness."""
    from eval import run_memory_eval as rme
    with pytest.raises(SystemExit) as exc:
        rme.run(["--arms", "closed_book,history", "--dump-blocks", "/tmp/x.jsonl"])
    assert exc.value.code == 2
    assert "needs a prefetch arm" in capsys.readouterr().err


def test_categories_is_validated_before_the_set_is_loaded(capsys):
    """A typo'd category names the real ones instead of scoring zero questions."""
    from eval import run_memory_eval as rme
    with pytest.raises(SystemExit) as exc:
        rme.run(["--arms", "prefetch_rel", "--categories", "not_a_category"])
    assert exc.value.code == 2
    assert "knowledge_update" in capsys.readouterr().err


def test_join_writes_the_committed_jsonl_form_and_nothing_the_header_denies(tmp_path):
    """`.jsonl` out: one header row with the result, then exactly n question rows.

    Two reasons this is a real boundary and not a formatting preference. The
    committed evidence of a measurement has to be a tracked file, and
    `.gitignore:42` keeps every `*.json` untracked — so the note cites a `.jsonl`,
    and the file it cites has to exist in that form. And the row count has to equal
    the header's `n`: an artifact whose rows disagree with its own `n` is read as a
    wider measurement than the one that was made.
    """
    from eval import run_memory_eval as rme

    def artifact(path: Path, correct: list[int]) -> Path:
        doc = {"eval": "lloydmemeval.run.v1", "arms": ["prefetch_rel"],
               "fact_snapshot": str(path.parent / "snap"),
               "rows": [{"id": f"q{i}", "arm": "prefetch_rel",
                         "category": "knowledge_update", "correct": c}
                        for i, c in enumerate(correct)]}
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    a = artifact(tmp_path / "noop.json", [1, 1, 0, 0])
    b = artifact(tmp_path / "on.json", [1, 1, 1, 0])
    out = tmp_path / "join" / "knowledge-update-join.jsonl"
    rme.join_cli(["--leg", f"noop={a}", "--leg", f"on={b}",
                  "--arm", "prefetch_rel", "--category", "knowledge_update",
                  "--out", str(out)])
    lines = out.read_text(encoding="utf-8").splitlines()
    head = json.loads(lines[0])
    assert head["_header"] == "run_memory_eval join" and head["n"] == 4
    assert head["diff"] == pytest.approx(0.25) and "per_question" not in head
    rows = [json.loads(l) for l in lines[1:]]
    assert len(rows) == head["n"] == 4
    assert {r["category"] for r in rows} == {"knowledge_update"}


def test_join_refuses_a_leg_that_scored_no_rows_of_the_named_category(tmp_path):
    """The other way a named bar can silently be a zero-question measurement."""
    from eval import run_memory_eval as rme

    def artifact(path: Path, cat: str) -> Path:
        doc = {"eval": "lloydmemeval.run.v1", "arms": ["prefetch_rel"],
               "rows": [{"id": "q1", "arm": "prefetch_rel", "category": cat,
                         "correct": 1}]}
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    a = artifact(tmp_path / "noop.json", "temporal")
    b = artifact(tmp_path / "on.json", "knowledge_update")
    with pytest.raises(SystemExit) as exc:
        rme.join_arms({"noop": rme.read_artifact(a), "on": rme.read_artifact(b)},
                      arm="prefetch_rel", metric="correct",
                      category="knowledge_update")
    assert "no" in str(exc.value).lower()


def _b_note() -> str:
    assert MEAS_B.is_file(), f"{MEAS_B} is the record measurement (b) was taken"
    return MEAS_B.read_text(encoding="utf-8")


def test_the_b_note_records_the_paired_delta_with_its_interval_and_both_commands():
    """Clause 1: the number, the interval, and the two command lines that made it."""
    note = _b_note()
    # The headline interval itself, not any bracketed number: the note carries
    # several Wilson intervals, and a check that matched one of those would pass on
    # a note that never stated the paired result.
    assert "+0.000, 95% CI [-0.113, +0.094]" in note.replace("**", ""), (
        "the paired delta and its 95% interval must be stated together")
    assert "[+0.000, +0.094]" in note, "the correct_strict / evidence rows are part of the record"
    assert re.search(r"n=53", note), "n is the 53 scored knowledge_update questions"
    assert "seed" in note and "n_resamples" in note, (
        "the interval is a bootstrap, so its seed and resample count are part of it")
    assert JOIN_B.is_file(), (
        f"{JOIN_B} is the join's own output; the interval in the note is readable "
        f"there and cannot be a transcription of a terminal")
    for snapshot in ("pair-2026-10-15/noop", "pair-2026-10-15/on"):
        assert snapshot in note, f"the {snapshot} leg's command line is missing"
    assert note.count("--arms prefetch_rel") >= 2, (
        "both arms' command lines must name the scored arm: --fact-snapshot alone "
        "does not say which <facts> ordering was scored")


def test_every_artifact_the_b_note_cites_is_a_tracked_file_and_not_ignored():
    """Clause 1's last half: the evidence a note cites has to survive `.gitignore`.

    `.gitignore:42` is a blanket `*.json`, so every `run`/`join` artifact — including
    the two artifacts this measurement was scored from — is invisible to git by
    default. A note that cites one of those would be citing a file that does not
    exist for anyone who checks it out, which is how a measurement becomes
    unauditable after the machine that made it is gone. `git check-ignore` is the
    only faithful reader of that rule, so the test asks git rather than re-implementing
    the pattern.
    """
    import subprocess

    note = _b_note()
    cited = sorted({name for name in re.findall(r"`([\w.+-]+\.(?:jsonl|md))`", note)
                    if (DIR_B / name).is_file()})
    assert len(cited) >= 4, (
        f"the note cites {cited}; it has to name the block dumps, the join and the "
        f"build manifest beside it")
    for name in cited:
        path = DIR_B / name
        probe = subprocess.run(
            ["git", "-C", str(ROOT), "check-ignore", "-q", str(path.relative_to(ROOT))],
            capture_output=True)
        assert probe.returncode != 0, (
            f"{name} is swallowed by .gitignore, so the evidence {name} is cited for "
            f"is untracked and unreadable to anyone checking this repo out")
        listed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
             str(path.relative_to(ROOT))], capture_output=True)
        assert listed.returncode == 0, f"{name} is not tracked"
    assert not list(DIR_B.glob("*.json")), (
        "a .json artifact in the measurement dir is gitignored by .gitignore's "
        "blanket `*.json`; the committed form is the .jsonl `--out` writes")


def _brace_names(spec: str) -> list[str]:
    """`witness-entity-facts-{noop,on}.jsonl` -> the two files it stands for."""
    m = re.search(r"\{([^}]*)\}", spec)
    if not m:
        return [spec]
    return [spec[:m.start()] + alt + spec[m.end():]
            for alt in m.group(1).split(",")]


def test_every_node_and_artifact_the_clause_map_names_resolves():
    """The map is a claim about this repo, so it is checked against this repo.

    The note's opening table is the entry point for anyone auditing one clause of
    #2768: it says which section holds the evidence, which file is the artifact, and
    which test node pins it. Each of those three can rot on its own — a renamed test
    node, a deleted artifact, a section heading reworded — and a reader following a
    stale pointer concludes the clause is unpinned, which is the failure this item has
    already paid for twice. So every backticked span in the map is resolved here:
    `path::node` must be a `def node(` in a file that exists, and every artifact name
    (brace form expanded) must be a tracked file.
    """
    import subprocess

    note = _b_note()
    start = note.find("## Clause map")
    assert start >= 0, "the note's clause map heading is what an auditor starts at"
    section = note[start:note.index("## What bar (b) asked for", start)]
    spans = re.findall(r"`([^`]+)`", section)
    nodes: list[tuple[str, str]] = []
    artifacts: list[str] = []
    last_file = None
    for span in spans:
        m = re.fullmatch(r"(tests/[\w/]+\.py)?(::)([a-z0-9_]+)", span)
        if m:
            file_part, _, node = m.group(1), m.group(2), m.group(3)
            if file_part:
                last_file = file_part
            assert last_file is not None, (
                f"{span} names a node before any test file appears in the map")
            nodes.append((last_file, node))
        elif re.fullmatch(r"[\w./+,-]+\.(jsonl|md|txt)", span):
            artifacts.append(span)
    assert len(nodes) >= 11, f"the map pins only {len(nodes)} node(s)"
    assert len(artifacts) >= 6, f"the map names only {artifacts}"
    sources: dict[str, str] = {}
    for rel, node in nodes:
        path = ROOT / rel
        assert path.is_file(), f"the map points at {rel}, which is not in the repo"
        sources.setdefault(rel, path.read_text(encoding="utf-8"))
        assert f"def {node}(" in sources[rel], (
            f"{rel} has no `def {node}(` — the map cites a test node that does not "
            f"exist, so the clause it pins reads as unpinned")
    for spec in artifacts:
        for name in _brace_names(spec):
            # The map sits in the measurement dir, so `../x/labels.txt` is a sibling
            # measurement's file, not one level above the dir.
            path = (DIR_B / name).resolve()
            assert path.is_file(), f"the map names {name}, which is not on disk"
            listed = subprocess.run(
                ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
                 str(path.relative_to(ROOT))], capture_output=True)
            assert listed.returncode == 0, f"{name} is cited by the map but untracked"
    for heading in ("The two legs", "The paired delta", "The witness",
                    "The bundled re-score", "Verdict on bar (b)"):
        assert heading in note, f"the map points at a section named {heading!r}"


def test_the_b_note_legs_both_scored_the_ordering_production_ships():
    """Clause 2 (#2778's rail, applied to the pair): no mismatch on the scored arm.

    `config.yaml` ships `prefetch.facts.rank: relevance`; `--arms` defaults to
    `closed_book,history,prefetch`, and the `prefetch` arm renders the confidence
    order unconditionally. A gain measured on that arm is not a gain for the
    ordering anyone runs, so the note's own command lines and both dumps have to
    say `prefetch_rel` — and the dumps' headers carry the runner's disclosure.
    """
    note = _b_note()
    assert "prefetch.facts.rank" in note
    for path in (DIR_B / "knowledge-update-blocks-noop.jsonl",
                 DIR_B / "knowledge-update-blocks-on.jsonl"):
        head = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        assert head["facts_rank"]["mismatch"] == [], (
            f"{path} scored an arm whose <facts> ordering is not the shipped one")


LEG_HEADERS = DIR_B / "leg-headers.jsonl"


def _header_rows(path: Path) -> dict[str, dict]:
    """Each leg's committed header row, keyed by leg name."""
    out: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if "_header" in row:
            continue
        out[row["leg"]] = row
    return out


def test_each_leg_artifacts_disclosure_is_committed_and_agrees_with_the_shipped_one():
    """Clause 2: each leg's ARTIFACT header, in a file a reader can actually open.

    The disclosure #2778 added lives in the `run` artifact, and every `run` artifact
    is `.json` — swallowed by `.gitignore:42`'s blanket `*.json`. So the claim "each
    leg's artifact carries the shipped `facts_rank` header with an empty mismatch"
    was, until `run_memory_eval.py headers`, checkable only through the block dumps:
    a different file, written by a different flag, that happens to reuse the same
    in-process disclosure. This pins the artifact's own header instead, and against
    the shipped function rather than a substring — a committed block that merely
    happened to contain the word `relevance` would pass a text search, so the row is
    required to equal `facts_rank_disclosure(arms, configured=…)` for the ordering
    `config.yaml` carries, `mismatch: []` included, and to carry the digest of the
    artifact it was read from so it cannot be quoted off some other file.
    """
    from eval import run_memory_eval as rme

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    configured = cfg["prefetch"]["facts"]["rank"]
    assert configured == "relevance", (
        "the shipped ordering is what this clause is about; if config moved, the "
        "expected block has to be re-derived rather than this assertion kept")
    assert LEG_HEADERS.is_file(), (
        f"{LEG_HEADERS} is the tracked projection of each leg's run-artifact header; "
        f"without it the disclosure clause 2 names sits in a gitignored .json")
    rows = _header_rows(LEG_HEADERS)
    assert {"noop", "on"} <= set(rows), f"{sorted(rows)} — both legs' rows are needed"
    for leg in ("noop", "on"):
        row = rows[leg]
        assert row["facts_rank"]["mismatch"] == [], (
            f"the {leg} leg scored an arm whose <facts> ordering is not the shipped "
            f"{configured!r}: {row['facts_rank']['mismatch']}")
        assert row["facts_rank"] == rme.facts_rank_disclosure(
            row["arms"], configured=configured), (
            f"the {leg} row's facts_rank block is not what "
            f"`facts_rank_disclosure({row['arms']}, configured={configured!r})` "
            f"returns: {row['facts_rank']}")
        assert row["fact_snapshot"].endswith(f"/{leg}"), (
            f"the {leg} row's artifact names {row['fact_snapshot']!r}, not the "
            f"{leg} snapshot tree, so the leg cannot be told apart from its pair")
        assert re.fullmatch(r"[0-9a-f]{64}", row["artifact_sha256"]), (
            f"the {leg} row carries no digest of the artifact it was projected from")
    assert f"`{LEG_HEADERS.name}`" in _b_note(), (
        f"the note has to cite {LEG_HEADERS.name} — the tracked-artifact check only "
        f"looks at the files the note names")


def _artifact(arm: str, *, leg: str = "on", disclose: bool = True) -> dict:
    """A `run` artifact shaped like the real one, small enough to hold in a test."""
    doc: dict = {
        "created": "2026-10-15T18:39:29", "set": {"version": "v3", "view": "dev"},
        "item": 2768, "arms": [arm], "min_category_n": 20, "wall_s": 210.0,
        "fact_snapshot": f"/scratch/pair-2026-10-15/{leg}",
        "prefetch_corpus": f"/scratch/pair-2026-10-15/{leg}/facts",
        "answerer": {"model": "Qwen3.8-Flash-Next-nvfp4", "temperature": 0},
        "judge": {"model": "djev"},
        "rows": [{"id": "lme-kn-013", "arm": arm, "category": "knowledge_update",
                  "correct": 1}],
    }
    if disclose:
        doc["facts_rank"] = {
            "config_key": "prefetch.facts.rank", "configured": "relevance",
            "arm_ordering": {arm: ("confidence" if arm == "prefetch" else "relevance")},
            "mismatch": ([{"arm": "prefetch", "rendered": "confidence",
                           "configured": "relevance"}] if arm == "prefetch" else [])}
    return doc


def test_the_headers_command_exits_nonzero_on_a_leg_that_is_not_the_shipped_ordering(
        tmp_path):
    """The rail clause 2 rests on is the command's exit status, not one assert.

    A measurement note is written by whoever ran the command, so "this committed
    header is empty of mismatch" has to be a property of the tool that writes it:
    `headers` returns 1 when a scored arm's ordering disagrees with the ordering the
    artifact itself says is configured. It still writes the row, because a mismatch
    is evidence too and refusing to write it is how a pair gets re-run until the
    field comes out empty; `--allow-mismatch` is how one is committed on purpose,
    and the waiver never rewrites the mismatch it waived.
    """
    from eval import run_memory_eval as rme

    good = tmp_path / "lloydmemeval-good.json"
    good.write_text(json.dumps(_artifact("prefetch_rel")), encoding="utf-8")
    bad = tmp_path / "lloydmemeval-bad.json"
    bad.write_text(json.dumps(_artifact("prefetch", leg="noop")), encoding="utf-8")
    out = tmp_path / "leg-headers.jsonl"

    assert rme.main(["headers", "--leg", f"on={good}", "--out", str(out)]) == 0
    assert _header_rows(out)["on"]["artifact_sha256"], (
        "the row names the digest of the file it was read from")

    assert rme.main(["headers", "--leg", f"noop={bad}", "--out", str(out)]) == 1, (
        "a leg whose scored arm renders the confidence order while the artifact "
        "names relevance as configured must fail the command, not merely a test")
    assert rme.main(["headers", "--leg", f"noop={bad}", "--out", str(out),
                     "--allow-mismatch"]) == 0
    assert _header_rows(out)["noop"]["facts_rank"]["mismatch"], (
        "--allow-mismatch commits the row WITH its mismatch visible; a cleared "
        "mismatch under the waiver would be a falsified artifact")


def test_the_headers_command_refuses_an_artifact_that_discloses_nothing(tmp_path):
    """A row without a `facts_rank` block reads as `mismatch: []` — so it is refused.

    Artifacts written before #2778 carry no disclosure at all. Projecting one would
    put a row in the measurement dir whose absence a later reader scans past, and the
    block exists precisely so that an empty list means CHECKED-and-agrees rather than
    not-checked.
    """
    from eval import run_memory_eval as rme

    plain = tmp_path / "lloydmemeval-pre2778.json"
    plain.write_text(json.dumps(_artifact("prefetch_rel", disclose=False)),
                     encoding="utf-8")
    out = tmp_path / "leg-headers.jsonl"
    with pytest.raises(SystemExit) as caught:
        rme.main(["headers", "--leg", f"on={plain}", "--out", str(out)])
    assert caught.value.code == 2
    assert not out.exists(), "a refused projection must not leave a half-written row"


def test_the_b_note_names_the_trees_and_keeps_every_path_out_of_the_live_root():
    """Clause 4: the seed tree and snapshot root are named, and no path is the live one.

    The live root is named by its canonical location rather than through
    `production_data_root()`: a checkout of this repo in a worktree gets its own
    `.lloyd-data`, so inside the round `production_data_root()` IS the tree the pair
    was built in, and reading it here would make the assertion pass on `main` and
    fail in exactly the tree that has to be checked.
    """
    note = _b_note()
    assert "seed" in note and "snapshot root" in note
    live = str(Path.home() / "lloyd-data")
    checked = 0
    for line in note.splitlines():
        if not line.lstrip().startswith("$"):
            continue
        checked += 1
        assert live not in line, f"an arm's command line reaches the live root: {line}"
        assert "~/lloyd-data" not in line, (
            f"an arm names the live root by its tilde form: {line}")
    assert checked >= 2, "the note must carry both arms' command lines"


def test_the_b_note_ends_on_the_bar_and_the_gate_is_still_noop():
    """Clauses 5 and 4's config half: a verdict, Alan's decision, and no arming."""
    import yaml
    note = _b_note()
    # The FINAL section, not the last N characters: "ends with" is about the note's
    # closing section, and a fixed window would drift as the prose around the verdict
    # is edited — silently moving the check off the verdict it exists to pin.
    tail = note.rsplit("\n## ", 1)[-1]
    assert tail.startswith("Verdict"), (
        "the note's last section must be the verdict, not prose that follows it")
    assert re.search(r"\bUNMET\b", tail), (
        "the note must end with a met-or-unmet verdict on bar (b)")
    assert "Alan" in tail, "the arming decision is Alan's, and the note has to say so"
    assert "not-triggered" in note or "not triggered" in note
    assert "5 E" in note and "55 P" in note, (
        "the re-score is not-triggered because the 2026-10-08 labels are 5 E / 55 P "
        "with 0 S/D rows, and the note cites that rather than asserting it")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["knowledge_graph"]["write_gate"]["mode"] == "noop", (
        "measurement (b) does not arm the gate: arming is Alan's ship action")

# ================ #4680: what a write is JUDGED against ======================
# Everything above is #1487's calibration of the gate on ONE file's rows. These tests
# widen the pool a write is judged against — the entity's active facts across its
# categories — and hold the bar exactly where the 400-write holdout put it
# (`eval/measurements/fact-write-gate-2026-09-25.md`: the 0.8 NOOP cutoff,
# `SHORTLIST_K = 1`, the same one `choice` question). The live shape that motivated
# them: `Recorded LLM step` holds 21 active rows created in 2026-11, all from
# `projects/lloyd/channel-eval/ai-engineer.md`, spread over `state`, `goal`,
# `general`, `skill` and `preference`. Every one of those writes reached an empty
# shortlist, because the file being written held none of the earlier copies.

#: `PARAPHRASE` with two content words appended — `every` and `retry`; `on` is not a
#: kept token, because `gate.tokens` drops tokens under 3 chars, digit runs and the
#: stopword list. The two texts keep 12 tokens in common out of the 14 between them,
#: so `jaccard` is 12/14 = **0.8571** (asserted at that value in the pool node below),
#: far over `SHORTLIST_FLOOR` 0.30, and `text_hash` differs because the texts differ in
#: content. The same claim, one file over.
RESTAT_AIM = PARAPHRASE + " on every retry"
# TWO content words appended, not one, since #4842. This block's fixture for "a
# near-paraphrase the gate must put to djev" was `PARAPHRASE + " again"`, and the
# identity rule now answers THAT shape in Python — measured 2026-12-04,
# `same_claim(PARAPHRASE + " again", PARAPHRASE)` is True (token Jaccard 0.9231), the same
# one-content-word-of-its-own shape as the 2026-12-04 leak (`... A/B test prompt ...` beside
# `... A/B prompt ...`, 0.875) — so no rule can catch the leak and keep the old fixture. These
# five nodes are about the pool, the cutoff and the modes — none of them about the word count —
# so the fixture grew by a second word and every claim they make stands.
#: Same subject, one shared token fewer's worth of difference, and a different value
#: named (`decode`, where the pool row says `prefill`): 11 of 13 = 0.8462, so it is
#: shortlisted and put to djev — and it is a fact worth having, so it has to survive
#: as an ADD when djev answers `different`.
RESTAT_OTHER_VALUE = ("stream_chat races SSE line reads against a cancel event to "
                      "allow stopping during decode")


def _index_other_category(root, category, *texts):
    """Write and INDEX one of the entity's OTHER category files.

    A row that exists only in a fact file is invisible to the pool, which reads
    `facts_idx`, so a pool test indexes rather than merely writing. The ids come from
    `app.fact_ids` because `shortlist` passes a candidate's own id through as the
    UPDATE target, and a fixture that invented them would be asserting on its own
    spelling.
    """
    from app import fact_ids
    path = root / ENTITY / f"{ENTITY}-{category}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"id": f"{fact_ids.category_prefix(category)}{i:03d}",
             "category": category, "fact": t, "confidence": 0.9,
             "created_at": "2026-11-01T00:00:00"}
            for i, t in enumerate(texts, 1)]
    path.write_text("---\n" + yaml.safe_dump({"entity": ENTITY, "category": category,
                                             "facts": rows}, sort_keys=False)
                    + "---\n", encoding="utf-8")
    kg_store.store().facts_idx.update_file(path, root=root)
    return path


def test_a_restatement_filed_under_another_category_reaches_the_decision(
        tree, monkeypatch):
    """Clause 1: the pool a write is judged against is the ENTITY's, not the file's.

    `Zedlink-preference.md` holds the claim; `Zedlink-state.md`, the file this write
    would create, holds nothing at all. Pre-#4680 `_fact_add` handed `gate_write` that
    empty state list, the shortlist came back empty (`reason: no_candidates`), djev was
    never asked, and the write went in — the entity gained a second active statement of
    one claim, which is how `Recorded LLM step` reached 21 rows. Now the pool carries
    the preference row, the shortlist is one deep, djev is asked once, and the verdict
    is honoured as a NOOP.

    The NOOP lands on the file the write was aimed at, not the file the candidate came
    from: no `Zedlink-state.md` exists afterwards, and the preference row is still the
    only one. The fact count on disk does not grow because an ADD was suppressed;
    nothing was removed, which is clause 5's ground.
    """
    root = tree
    assert gate.entity_fact_pool(ENTITY, exclude_category=CAT) == [], (
        "nothing else is indexed for this entity, so the pool is honestly empty")
    _index_other_category(root, "preference", PARAPHRASE)
    pool = gate.entity_fact_pool(ENTITY, exclude_category=CAT)
    assert [r["fact"] for r in pool] == [PARAPHRASE], pool
    assert pool[0]["category"] == "preference"
    assert gate.entity_fact_pool(ENTITY, exclude_category="preference") == [], (
        "the pool is the entity's OTHER categories, never the caller's own")
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    verdict, decision = gate.gate_write(ENTITY, CAT, RESTAT_AIM, [], mode_="noop",
                                        now_iso="2026-11-29T00:00:00",
                                        source_doc="x.md")
    assert (verdict, decision.verdict) == ("noop", "noop"), (verdict, decision)
    assert len(fake.calls) == 1, (
        "a pool candidate has to reach djev; an empty shortlist is ADD without "
        "asking, which is the miss that wrote those 21 rows")
    # The canvas names the TARGET category and carries the pool row's text: what got
    # wider is what it is compared against, not what is being written.
    assert PARAPHRASE in fake.calls[0]["state"], fake.calls[0]["state"][:400]
    assert "Category: state" in fake.calls[0]["state"], fake.calls[0]["state"][:200]
    assert decision.candidates[0]["category"] == "preference"
    assert not (root / ENTITY / f"{ENTITY}-state.md").exists(), (
        "a suppressed write leaves no file behind")
    assert [x["fact"] for x in _rows()] == [PARAPHRASE], _rows()


def test_the_widened_pool_suppresses_only_at_the_noop_cutoff(tree, monkeypatch):
    """Clause 3: a wider pool, an identical bar, `SHORTLIST_K = 1` untouched.

    One pool row, the same shortlist, `restated` either side of `NOOP_THRESHOLD`, and
    the verdicts split there and nowhere else: the pool changes WHO IS ASKED and never
    WHAT HAS TO BE PROVEN. The third case is the operational one — a new fact that
    overlaps the pool row at 0.8462 but names a different value is shortlisted, put to
    djev, answered `different`, and written. A widening that suppressed THAT would be a
    data-loss bug wearing a dedupe's clothes.

    `SHORTLIST_K` and both thresholds are asserted from the module, not a fixture: were
    the candidate count 6 again, this calibration would no longer apply — on the
    400-write holdout 12 of 81 NOOPs dropped a detail the new fact carried with up to 6
    candidates on one canvas, against 1 of 77 with one.
    """
    root = tree
    assert (gate.NOOP_THRESHOLD, gate.UPDATE_THRESHOLD) == (0.8, 0.3)
    assert (gate.SHORTLIST_K, gate.SHORTLIST_FLOOR, gate.LABEL_MASS_FLOOR) == \
        (1, 0.30, 0.30)
    _index_other_category(root, "preference", PARAPHRASE)
    assert round(gate.jaccard(gate.tokens(RESTAT_AIM),
                               gate.tokens(PARAPHRASE)), 4) == 0.8571, (
        "12 of the 14 tokens the two texts keep between them — still shortlisted, "
        "still nowhere near a rule this fixture can trigger")
    assert not gate.same_claim(RESTAT_AIM, PARAPHRASE), (
        "two content words of its own is over `RESTATE_EXTRA`: djev judges this shape")
    assert round(gate.jaccard(gate.tokens(RESTAT_OTHER_VALUE),
                              gate.tokens(PARAPHRASE)), 4) == 0.8462
    assert gate.jaccard(gate.tokens(OTHER), gate.tokens(PARAPHRASE)) == 0.0, (
        "an unrelated fact is never shortlisted, from the pool or from the file")
    for text, probs, expected in (
            (RESTAT_AIM, {"different": 0.05, "restated": 0.79,
                          "superseded": 0.16}, "add"),
            (RESTAT_AIM, {"different": 0.02, "restated": 0.80,
                          "superseded": 0.18}, "noop"),
            (RESTAT_OTHER_VALUE, DIFFERENT, "add")):
        fake = _arm(monkeypatch, "noop", Djev(probs))
        verdict, decision = gate.gate_write(ENTITY, CAT, text, [], mode_="noop",
                                            now_iso="2026-11-29T00:00:00",
                                            source_doc="x.md")
        assert verdict == expected, (text, probs, verdict)
        assert len(fake.calls) == 1, "a shortlisted pool row is always put to djev"
        assert len(decision.candidates) == 1, (
            "one candidate reaches the canvas whether it came from the file or the pool")
        assert decision.candidates[0]["category"] == "preference"
        # The marker is on the candidate in the decision; `as_dict()` projects
        # candidates to fact_id/fact/jaccard, so what the log carries instead is the
        # candidate's fact_id, whose `pref` prefix already names its category.
        assert decision.candidates[0][gate.CROSS_CATEGORY_KEY] is True
        # `as_dict` projects candidates to fact_id/fact/jaccard, so the published
        # row cannot carry the marker — but the id it does publish, `pref001`, already
        # names the FILE a suppression was judged against.
        assert decision.as_dict()["candidates"][0]["fact_id"] == "pref001"
        assert decision.candidates[0]["jaccard"] >= gate.SHORTLIST_FLOOR
    # `gate_write` decides; the CALLER writes an ADD. What this loop proves is that
    # the two restatements were refused and the different claim was not, at one
    # threshold, with one candidate each time.
    assert root is not None


def test_a_pool_named_update_writes_the_fact_and_stamps_nothing(tree, monkeypatch):
    """Clause 5's floor: the widened pool may SUPPRESS, it may not RETIRE.

    `mode_="on"` — the reserved mode, forced by argument so the shipped `noop` is not
    what is being measured — turns a `superseded` verdict into an `update`: append the
    new fact and stamp `expired_at` on the one fact the decision named. When that fact
    arrived through `cross_category` it lives in `Zedlink-preference.md`, a file this
    write holds no lock on: `_apply_write` searches the list it was handed, finds no
    such row, and the verdict degrades to ADD. The fact is written and nothing is
    expired, which is #499's expire-never ruling surviving the change that let the gate
    see other files at all.
    """
    root = tree
    _index_other_category(root, "preference", PARAPHRASE)
    _arm(monkeypatch, "on", Djev(SUPERSEDED))
    verdict, decision = gate.gate_write(ENTITY, CAT, RESTAT_AIM, [], mode_="on",
                                        now_iso="2026-11-29T00:00:00",
                                        source_doc="x.md")
    assert verdict == "add", "a pool candidate cannot be an UPDATE target"
    assert decision.verdict == "update", decision.verdict
    assert decision.reason.startswith("superseded p=0.700"), decision.reason
    assert decision.target["fact_id"] == "pref001", decision.target
    # The write itself is the caller's to perform on an ADD; what the gate owes is
    # that it did not expire the row it cannot see inside.
    pref = [x for x in _rows() if x["category"] == "preference"]
    assert len(pref) == 1 and pref[0]["expired_at"] is None \
        and pref[0]["invalid_at"] is None, pref


def test_the_widened_pool_changes_nothing_when_djev_cannot_answer(tree,
                                                                  monkeypatch):
    """Clause 4, the djev half: more candidates, not a new power to block a write.

    The pool row is shortlisted, so the call is made; then djev raises, returns no
    payload at all, returns one with no answers, or splits 0.50/0.50 between `restated`
    and `different`. Every one of those is ADD and is reported as a fail-open ADD, so a
    reviewer reading `fact-write-gate.jsonl` can tell them apart from a judgement. The
    widened pool had to leave that exactly as #1487 shipped it: the only
    reason a 3-second stall is allowed on a write path at all is that a stall costs a
    duplicate and never a write. (The late-partial shape is #1487's own `ask()` test,
    which this change does not touch.)
    """
    root = tree
    _index_other_category(root, "preference", PARAPHRASE)
    empty_canvas = lambda *a, **kw: djev._build(  # noqa: E731 - one use, one shape
        {"answers": {}, "diagnostics": {}}, 12.0, None, gate.SEAM)
    for name, stub, reason, ids in (
            ("raises", lambda *a, **kw: (_ for _ in ()).throw(
                RuntimeError("GPU 2 busy")), "error:RuntimeError", []),
            ("no-payload", lambda *a, **kw: None, "djev_failed", ["pref001"]),
            ("no-answers", empty_canvas, "below_threshold", ["pref001"]),
            ("half-split", Djev({"different": 0.5, "restated": 0.5}),
             "below_threshold", ["pref001"])):
        _arm(monkeypatch, "noop", stub)
        verdict, decision = gate.gate_write(ENTITY, CAT, RESTAT_AIM, [],
                                            mode_="noop",
                                            now_iso="2026-11-29T00:00:00",
                                            source_doc="x.md")
        assert verdict == "add", (name, verdict, decision.reason)
        assert decision.reason == reason, (name, decision.reason)
        # Three of the four shortlisted the pool row and then could not act on it: the
        # write was held open by the missing answer, never by an empty comparison. The
        # raising case carries no candidates at all, because #1487's exception path
        # returns a bare Decision — the verdict is ADD either way.
        assert [c.get("id") for c in decision.candidates] == ids, (
            name, decision.candidates)


def test_a_pool_read_that_cannot_be_served_fails_open_to_the_narrow_view(
        tree, monkeypatch):
    """Clause 4, the store half — a boundary #1487 never had to answer for.

    The pool is a second system on the write path now (`kg.sqlite`), so it needs
    djev's own direction of failure: a store that cannot be read yields an empty pool
    and the gate decides on the rows it was handed, which is what it did before pools
    existed. It must never turn a store outage into a blocked write, and it must not
    raise either, because `_fact_add` wraps nothing around `gate_write` — an exception
    out of the read would surface as a failed fact write.

    `gate_write` is called with the file's own rows so this measures the POOL's
    fail-open alone, not the store read `fact_add` makes for its verbatim check.
    """
    root = tree
    _index_other_category(root, "preference", PARAPHRASE)
    import app.kg_store as ks
    monkeypatch.setattr(ks, "store",
                        lambda: (_ for _ in ()).throw(
                            ks.StoreUnavailable("no kg.sqlite here")))
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    assert gate.entity_fact_pool(ENTITY, exclude_category=CAT) == []
    verdict, decision = gate.gate_write(ENTITY, CAT, RESTAT_AIM, [], mode_="noop",
                                        now_iso="2026-11-29T00:00:00",
                                        source_doc="x.md")
    assert verdict == "add" and decision.reason == "no_candidates", (verdict, decision)
    assert decision.asked is False, (
        "an unreadable pool is not a djev failure: nothing was ever asked")
    assert fake.calls == [], "no pool, no candidate, so djev is never asked"


def test_the_verbatim_guard_answers_first_with_a_pool_present(tree, monkeypatch):
    """Clause 4, #499's half: widening the pool did not reorder the guards.

    The store now holds a row that overlaps this text perfectly (`jaccard` 1.0), so a
    byte-identical re-statement COULD be routed to djev and answered semantically. It
    is not: the verbatim `(entity, text_hash)` refusal still runs first and names the
    file, and the gate is never consulted. #1487 put itself after that guard
    deliberately — a hash answers a byte twin for free — and a wider pool is no reason
    to start spending a model call on one.
    """
    root = tree
    _index_other_category(root, "preference", OLD)
    assert gate.jaccard(gate.tokens(OLD), gate.tokens(OLD)) == 1.0
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    r = _add(OLD)
    assert r.get("duplicate") and r["verdict"] == "noop", r
    assert fake.calls == [], "a byte-identical row is a hash answer, never a djev call"
    assert not (root / ENTITY / f"{ENTITY}-state.md").exists()
    # The two guards are independent, not redundant: asked directly about that same
    # byte-identical text with no file list of its own, the gate DOES shortlist the pool
    # row at jaccard 1.0 and answer it. The ordering above is `fact_add`'s choice, not
    # the gate being unable to see the row. Since #4842 the gate's answer is the
    # deterministic one — a byte-identical row's content is trivially contained — so
    # the independence is shown by the candidate it names, not by a model call.
    verdict, decision = gate.gate_write(ENTITY, CAT, OLD, [], mode_="noop",
                                        now_iso="2026-11-29T00:00:00",
                                        source_doc="x.md")
    assert (verdict, decision.reason) == ("noop", gate.RESTATE_REASON), decision
    assert decision.candidates[0]["jaccard"] == 1.0, decision.candidates
    assert fake.calls == [], "a row the identity rule can answer costs no model call"


def test_restatements_suppress_without_stamping_anything(tree, monkeypatch):
    """Clause 5: under the shipped `noop` mode, suppressing is ALL the pool may do.

    Four writes of one claim against one pool row in another category, every one
    answered `noop`. Nothing is written; the preference row that suppressed them is
    still active afterwards with `expired_at` and `invalid_at` both null, and the store
    holds exactly the row it held before. This is the mode `config.yaml` ships —
    asserted here rather than assumed, and `knowledge_graph.write_gate` sits in
    `scripts/automod/spec.py::CONFIG_DENIED_KEYS`, so no round can move it — which is
    why widening the pool cannot repair or retire the ~1,100 same-source rows already
    active: #499's expire-never ruling stands through a wider READ.
    """
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["knowledge_graph"]["write_gate"]["mode"] == "noop", (
        "this test measures the shipped mode, not one it chose")
    assert "CONFIG_DENIED_KEYS" in (ROOT / "scripts/automod/spec.py").read_text(
        encoding="utf-8")
    root = tree
    _index_other_category(root, "preference", PARAPHRASE)
    _arm(monkeypatch, "noop", Djev(RESTATED))
    before = kg_store.store().facts_idx.count(active_only=True)
    for _ in range(4):
        verdict, decision = gate.gate_write(ENTITY, CAT, RESTAT_AIM, [], mode_="noop",
                                            now_iso="2026-11-29T00:00:00",
                                            source_doc="x.md")
        assert verdict == "noop" and decision.verdict == "noop", (verdict, decision)
    pref = [x for x in _rows() if x["category"] == "preference"]
    assert len(pref) == 1, "suppressing created nothing"
    assert pref[0]["expired_at"] is None and pref[0]["invalid_at"] is None, pref[0]
    assert not (root / ENTITY / f"{ENTITY}-state.md").exists()
    assert kg_store.store().facts_idx.count(active_only=True) == before


def test_fact_add_still_judges_only_its_own_category(tree, monkeypatch):
    """The scope call #4680 did NOT take, pinned so it stays a decision, not a default.

    The 0.8 cutoff was measured on same-category pairs
    (`eval/measurements/fact-write-gate-2026-09-25.md`: 160 hand-labelled replay
    pairs). Whether a hand-written `fact_add` should be suppressed by a fact in a
    DIFFERENT category of the same entity is the capture owner's call, informed by the
    `noop` rows of `fact-write-gate.jsonl` — the item lists it as owed, so
    `agent_mcp/facts.py` passes `read_pool=False`. This is the same pool row that
    clause 1 suppresses on the nightly path; here the write lands and djev is never
    consulted, which is what that argument buys and what breaks if it is dropped.
    """
    root = tree
    _index_other_category(root, "preference", PARAPHRASE)
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    r = _add(RESTAT_AIM)
    assert r.get("success") and not r.get("skipped"), r
    assert fake.calls == [], "fact_add's pool is the file it names, as calibrated"
    assert [f["fact"] for f in _file_facts(root)] == [RESTAT_AIM]


# ── #4842: the deterministic voice-flip restatement rule ────────────────────
#
# Every logged string in this block was read back out of
# `~/lloyd-data/_pipeline/vault-derived/fact-write-gate.jsonl` on 2026-12-04 — the
# row's own `fact` and the top entry of its `candidates` — not reconstructed from
# the item's prose, which paraphrases them. The store's own row for 2026-11-30 is
# TWO rows, one at 03:08 and one at 07:33, which is why the tuple below carries
# three voice-flip pairs plus the 12-04 odd one out.


def _facts_of(path):
    """The fact list of ONE category file, whatever it is."""
    if not path.exists():
        return []
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1])["facts"]


def _pool_row(root, text, category="state", n=7, entity=ENTITY):
    """Write and INDEX one ACTIVE row of this entity, so the gate can see it.

    A row that exists only in a fact file is invisible to the pool, which reads
    `facts_idx` — the same reason `_index_other_category` indexes rather than
    writes. The id comes from `app.fact_ids` because `shortlist` passes a
    candidate's own id through as the target, and a fixture that invented the
    spelling would be asserting on itself.
    """
    from app import fact_ids
    path = root / entity / f"{entity}-{category}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"id": f"{fact_ids.category_prefix(category)}{n:03d}",
             "category": category, "fact": text, "confidence": 0.9,
             "created_at": "2026-11-01T00:00:00"}]
    path.write_text("---\n" + yaml.safe_dump({"entity": entity, "category": category,
                                             "facts": rows}, sort_keys=False)
                    + "---\n", encoding="utf-8")
    kg_store.store().facts_idx.update_file(path, root=root)
    return path


#: The four `Recorded LLM step` writes the item names, all logged AFTER #4680 landed
#: (`509857914`, 2026-11-28T18:35), each paired with the active row the log
#: shortlisted for it. Logged P(restated) and what became of each:
#:   2026-11-29T22:47  0.0249 `different` -> written
#:   2026-11-30T03:08  0.0539 `different` -> written
#:   2026-11-30T07:33  0.7607 `restated`  -> written, under the 0.8 cutoff
#:   2026-12-04T04:24  0.7794 `restated`  -> written, under the 0.8 cutoff
#: Two the engine called a different claim outright; two it called a restatement and
#: the cutoff let through. The first three differ only in a modal or in `its` —
#: `should be` / `can be` / `is to be` against `is` — which `same_claim` answers in
#: Python. The fourth adds the content word `test`, so it is left to djev, which the
#: last node in this block pins rather than hides.
LEAK_2026_11_29 = (
    "One recorded LLM step of a recurring worker job should be replayed with its exact "
    "captured context to A/B prompt and model changes without running the full job.",
    "One recorded LLM step of a recurring worker job is replayed with its exact "
    "captured context to A/B prompt and model changes without running the full job.")
LEAK_2026_11_30 = (
    "One recorded LLM step of a recurring worker job can be replayed with its exact "
    "captured context to A/B prompt and model changes.",
    "One recorded LLM step of a recurring worker job is replayed with its exact "
    "captured context to A/B prompt and model changes.")
LEAK_2026_11_30_B = (
    "One recorded LLM step of a recurring worker job is to be replayed with its exact "
    "captured context to A/B prompt and model changes without running the full job.",
    "One recorded LLM step of a recurring worker job should be replayed with its exact "
    "captured context to A/B prompt and model changes without running the full job.")
#: The other three post-landing writes of the same entity, same extraction. Two of them
#: decide the shape of the rule: 2026-12-03T06:40 and 2026-12-04T04:24 each ADD one
#: content word (`worker`, `test`) to the row they restate, so a rule reading only
#: new-into-old stops the first three nights and lets the entity keep gaining a row
#: every night after — which is what #4842's owed check will measure. 2026-11-28 SWAPS
#: a noun and must NOT be refused.
LEAK_2026_11_28_SWAP = (
    "Can be replayed with its exact captured context to A/B prompt and model changes "
    "without running the full workflow.",
    "Can be replayed with its exact captured context to A/B prompt and model changes "
    "without running the full job.")
LEAK_2026_12_02 = (
    "A Recorded LLM step can be replayed with exact captured context to A/B prompt and "
    "model changes.",
    "A recorded LLM step can be replayed with exact captured context to A/B test prompt "
    "and model changes.")
LEAK_2026_12_03 = (
    "Is replayed with exact captured context to A/B prompt and model changes without "
    "running the whole worker job.",
    "Can be replayed with its exact captured context to A/B prompt and model changes "
    "without running the whole job.")
#: Clause 4's fourth pair: adds `test`, which `RESTATE_EXTRA = 1` covers — one wobble
#: in either direction is one sentence, which is what these two rows are.
LEAK_2026_12_04 = (
    "Is replayed with exact captured context to A/B test prompt and model changes "
    "without running the whole worker job.",
    "Is replayed with exact captured context to A/B prompt and model changes without "
    "running the whole worker job.")

#: EVERY write this entity made after the landing — the whole census, so the rule is
#: graded against the leak and not against a selection of it: (the write, the row it was
#: judged against, whether THIS rule refuses it, the P(restated) djev logged on its way
#: to writing it anyway). Six of the seven are refused; the swap is not. The four clause
#: 4 names are the first three plus 2026-12-04.
VOICE_FLIP_LEAKS = (
    (LEAK_2026_11_29[0], LEAK_2026_11_29[1], True, 0.0249),
    (LEAK_2026_11_30[0], LEAK_2026_11_30[1], True, 0.0539),
    (LEAK_2026_11_30_B[0], LEAK_2026_11_30_B[1], True, 0.7607),
    (LEAK_2026_12_02[0], LEAK_2026_12_02[1], True, 0.0693),
    (LEAK_2026_12_03[0], LEAK_2026_12_03[1], True, 0.6635),
    (LEAK_2026_12_04[0], LEAK_2026_12_04[1], True, 0.7794),
    (LEAK_2026_11_28_SWAP[0], LEAK_2026_11_28_SWAP[1], False, 0.0337))

#: Real rows of the 09-25 labelled replay (`replay_k1`, hand label P = a new pairing)
#: that grow the stored claim by TWO content words, and are refused entry by
#: `RESTATE_EXTRA = 1`. The arm's ceiling: past one wobble the write is a fact with
#: detail in it, and the labels say so — at that size measured NOOP rightness would
#: fall from 76/77 to 76/78.
TWO_WORD_GROWTH_PAIRS = (
    ("Self-diagnostics create a feedback loop where agents flag their own degradation, "
     "enabling faster triage and automated alerting.",
     "Self-diagnostics create a feedback loop where agents flag their own degradation, "
     "enabling automated alerting."),
    ("MCP (Model Context Protocol) is a foundational protocol created by Ido Salomon "
     "for agent context sharing.",
     "MCP (Model Context Protocol) is a foundational protocol for agent context sharing."),
    ("PR #75669 fixes subagent completion announcements being dropped when steer and "
     "fallback fail.",
     "PR #75669 fixes subagent completion announcements to fall through to gateway "
     "calls when steer and fallback fail."))

#: The three `openclaw` version rows logged 2026-11-28T06:37 that the clause names,
#: all decided ADD and all correct: each states a version or a date the candidate
#: does not. Their logged P(restated) is 0.0030, 0.0021 and 0.0002 — the engine was
#: never tempted — and the first two sit at token Jaccard 1.0, which is the trap:
#: `tokens()` drops every token under 3 characters, so `23`, `3.2`, `03` and `24`
#: vanish and the pair looks identical. `same_claim` reads `_ALNUM` at any length and
#: refuses across a digit.
OPENCLAW_VERSION_PAIRS = (
    ("OpenClaw released version 2026.3.23 on 2026-03-24.",
     "OpenClaw version 2026.3.2 was released on 2026-03-03."),
    ("OpenClaw released version 2026.3.22 on 2026-03-24.",
     "OpenClaw version 2026.3.2 was released on 2026-03-03."),
    ("OpenClaw released version 2026.3.22-beta.1 on 2026-03-24.",
     "OpenClaw released version v2026.4.29-beta.1 on 2026-05-01."))

#: A real logged pair that differs ONLY by a negation, at token Jaccard 1.0
#: (`no ... should be emitted` against `should not be emitted`), logged
#: 2026-11-28T06:37 and written. `_CONTAIN_STOP` holds negations out of its
#: drop-list by design ("a negation is information"), so `no`/`not` survive into
#: the content sets and containment fails on its own. The guard that reads
#: negations on the RAW tokens is the second lock, and
#: `GUARD_ONLY_NEGATION_PAIR` is the case that needs it.
NEGATION_FLIP_PAIR = (
    "When the model-thinking debug flag is disabled, no model-thinking logs should "
    "be emitted.",
    "When the model-thinking debug flag is disabled, model-thinking logs should not "
    "be emitted.")

#: The sharpest number boundary the log holds: two rows identical but for the beta
#: number, token Jaccard 1.0, logged 2026-11-28T06:37 and written. A rule built on
#: containment alone would answer this one and lose the difference between beta.2
#: and beta.3, which is the fact.
#: The case only the raw-token guard can refuse: the plain sentence IS content-
#: contained in the negated one (it simply lacks `not`), so containment is TRUE and
#: without `_agree_on_numbers_and_negations` the rule would refuse a claim that
#: negates it. `content(a) < content(b)` is asserted below as the proof that the
#: guard, not a token difference, is what stops it.
GUARD_ONLY_NEGATION_PAIR = (
    "The write gate is armed in shadow mode.",
    "The write gate is not armed in shadow mode.")

BETA_NUMBER_PAIR = (
    "Released version v2026.6.1-beta.2, improving recovery from interrupted tool "
    "calls and stabilizing channel delivery.",
    "Released version v2026.6.1-beta.3, improving recovery from interrupted tool "
    "calls and stabilizing channel delivery.")

#: A sub-threshold `restated` answer: the shipped cutoff is 0.8, so djev calling a
#: write a restatement at 0.70 still results in ADD. Used to show a pair reaching
#: djev is decided exactly as it was before this rule existed.
SUB_THRESHOLD_RESTATED = {"different": 0.25, "restated": 0.70, "superseded": 0.05}


def _log_rows():
    """Every row `log_decision` appended since the fixture pointed the log at tmp."""
    log = paths.FACT_WRITE_GATE_LOG
    if not log.exists():
        return []
    return [json.loads(line) for line in
            log.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_a_voice_flip_is_refused_in_python_before_djev_is_asked(tree, monkeypatch):
    """Clause 1. The 2026-11-29 leak, replayed from the strings the log recorded.

    `_pool_row` indexes the ACTIVE row the entity actually held that night; the write
    is the logged text, which restates it with `is` promoted to `should be` and adds
    no content word. Before #4842 this pair reached djev and came back `different` at
    P(restated) 0.0249 — the engine called it a new claim, so the row was written and
    the entity grew. Now `decide` answers in Python: djev is never called
    (`fake.calls == 0`, not merely `decision.asked`, which a fail-open also sets), the
    reason names `restated_noop` rather than `below_threshold`, and because nothing
    was asked there are no probabilities and no latency to log.
    """
    root = tree
    _pool_row(root, LEAK_2026_11_29[1], category="general")
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    verdict, decision = gate.gate_write(ENTITY, CAT, LEAK_2026_11_29[0], [],
                                        mode_="noop", now_iso="2026-12-04T04:24:58",
                                        source_doc="projects/lloyd/channel-eval/ai-engineer.md")
    assert verdict == "noop", decision.reason
    assert decision.reason == gate.RESTATE_REASON == "restated_noop", decision.reason
    assert decision.verdict == "noop" and not decision.asked, decision
    assert fake.calls == [], "the rule decides WITHOUT a djev judgement"
    assert decision.answers == {} and decision.latency_ms is None, (
        "a verdict with no model call carries no answers and no latency: the "
        "probability lives in `answers`, which is empty because nothing was asked")
    assert decision.candidates and decision.candidates[0]["fact"] == LEAK_2026_11_29[1]
    assert decision.target["fact"] == LEAK_2026_11_29[1], "the log names what it matched"
    row, = _log_rows()
    assert row["reason"] == "restated_noop" and row["verdict"] == "noop", row
    assert row["applied"] == "noop" and row["asked"] is False, row
    assert not (root / ENTITY / f"{ENTITY}-{CAT}.md").exists(), "suppressed, not written"


def test_the_identity_rule_is_reached_through_the_cross_category_argument(monkeypatch):
    """The seam `agent_mcp/facts.py` uses: `gate_write(..., cross_category=...)`.

    Pinned at that argument, not at the extractor: the pool list is where the #4680 widening
    lives, and the voice-flip row here is filed in the entity's OTHER category, so the rule
    has to be reached with the pool in hand and must refuse with djev unasked. The layer
    above it — the nightly extractor's own function — is the node below, and no. this is not
    the same call twice: `gate_write` is reachable from `facts._fact_add`, which only runs
    once a file is being opened, and from `fact_extractor._gate_paraphrases`, which is where
    a nightly write is actually refused.
    """
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    verdict, decision = gate.gate_write(
        ENTITY, CAT, LEAK_2026_11_29[0], [], mode_="noop", now_iso="2026-12-04T04:24:58",
        source_doc="projects/lloyd/channel-eval/ai-engineer.md",
        cross_category=[{"fact_id": "ai-engineer.md:preference:7",
                         "fact": LEAK_2026_11_29[1], "category": "preference"}])
    assert (verdict, decision.reason) == ("noop", gate.RESTATE_REASON), decision.reason
    assert fake.calls == []


def test_the_identity_rule_answers_the_pair_the_extractor_itself_writes(tree, monkeypatch):
    """The process boundary this item is about: `FactExtractor.write_fact_file`.

    The nightly writer reaches the gate through one path — `write_fact_file` →
    `_gate_paraphrases` → `gate_write` at
    `scripts/memory/next-gen-memory/fact_extractor.py:840` — which pulls the same-entity pool
    out of the store and forwards only the surviving rows to `facts._fact_add`. Driving THAT
    with a pair the rule answers is the only proof the rule fires on the path a nightly run
    takes: the two nodes above call `gate_write` from this file, which says nothing about
    whether the extractor's pool ever hands the pair over — and #4680's cross-category leak
    went six nights precisely because nothing on that path was ever witnessed. djev is armed
    with the `restated` answer the log recorded for this pair on 2026-11-29 and must come back
    unasked; the row must not reach the file, and the row it restates must not expire.

    The active row is written first through the SAME entry point, in the entity's other
    category, so the pool is whatever the extractor really reads — not a list this test
    hands it.
    """
    root = tree
    e = _load_extractor().FactExtractor()
    e.facts_dir = root
    row = lambda t, c: {"fact": t, "confidence": 0.9, "category": c}  # noqa: E731
    e.write_fact_file(ENTITY, "preference", {"facts": [row(LEAK_2026_11_29[1], "preference")]})
    assert (root / ENTITY / f"{ENTITY}-preference.md").exists(), (
        "the active row has to be in the store the extractor reads its pool from, or this "
        "node proves only that an empty pool adds")
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    e.write_fact_file(ENTITY, CAT, {"facts": [row(LEAK_2026_11_29[0], CAT)]})
    assert fake.calls == [], "the extractor reached the rule; djev was never asked"
    # `write_fact_file` still lays the file's skeleton down when every row is held back —
    # front matter and an empty `## Facts` — so the claim is about the ROW, and `_file_facts`
    # reads exactly the list a later run would shortlist against.
    assert _file_facts(root) == [], (
        "the pair landed as a fact the rule was supposed to answer before the writer ran: "
        f"{[x['fact'] for x in _file_facts(root)]}")
    for r in _rows():
        assert r["expired_at"] is None and r["invalid_at"] is None, (
            "the extractor path stamped a row while refusing a restatement: "
            f"{r['fact_id']} {r['fact']}")
    refused, = [r for r in _log_rows() if r["reason"] == gate.RESTATE_REASON]
    assert refused["asked"] is False and refused["applied"] == "noop", refused


def test_the_rule_never_fires_across_a_number_or_a_negation():
    """Clause 2, the unit half: every real pair where containment is NOT the answer.

    `same_claim` is the only place the boundary lives, so it is pinned directly, pair
    by pair, before any of them is dressed up as a write:
      * the three logged `openclaw` version rows — the first two at token Jaccard 1.0,
        where `tokens()` collapses `23`/`3.2`/`03`/`24` and a `jaccard == 1.0` rule
        would refuse them;
      * the beta.2 / beta.3 row, identical but for one digit, also at Jaccard 1.0;
      * the model-thinking row, where `no ... should be` flips to `should not be`. Its two
        CONTENT sets are NOT equal: `_CONTAIN_STOP` deliberately keeps negations, so each
        side holds one the other lacks and they differ by exactly `{'no', 'not'}` — asserted
        below, because the sentence this node used to carry claimed the opposite and read the
        ignore-list as if it dropped both words. Containment therefore fails at the set
        itself, and the raw-token negation guard is a second belt behind it. The case ONLY
        that guard saves is `GUARD_ONLY_NEGATION_PAIR`, whose plain sentence IS content-
        contained in its own negation.
    Also pinned: the shipped `tokens()` collapse this rule deliberately refuses to
    inherit, so a future edit cannot reach back to it by accident.
    """
    g_cs = gate._CONTAIN_STOP
    for new, old in OPENCLAW_VERSION_PAIRS:
        assert not gate.same_claim(new, old), (new, old)
    assert gate.jaccard(gate.tokens(OPENCLAW_VERSION_PAIRS[0][0]),
                        gate.tokens(OPENCLAW_VERSION_PAIRS[0][1])) == 1.0, (
        "a jaccard==1.0 rule would have refused this version row; the item's own "
        "warning is that `tokens()` is the wrong normalisation")
    digits = lambda s: {t for t in gate.content(s) if any(c.isdigit() for c in t)}  # noqa: E731
    assert digits(OPENCLAW_VERSION_PAIRS[0][0]) != digits(OPENCLAW_VERSION_PAIRS[0][1]), (
        "`tokens()` cannot tell these two releases apart at all; what saves them is that "
        "`content()` reads `_ALNUM` and keeps every digit, which is the only reason the "
        "containment test below has anything to refuse on")
    assert not gate.same_claim(*BETA_NUMBER_PAIR), "one digit apart is never a restatement"
    assert not gate.same_claim(*NEGATION_FLIP_PAIR), "a negation flip is never a restatement"
    assert not gate.same_claim(*GUARD_ONLY_NEGATION_PAIR)
    assert gate.content(GUARD_ONLY_NEGATION_PAIR[0]) < gate.content(
        GUARD_ONLY_NEGATION_PAIR[1]), (
        "containment IS satisfied here, so the refusal can only be the raw-token "
        "negation guard: without it the plain claim would be refused by its negation")
    assert "not" not in g_cs and "no" not in g_cs, (
        "`_CONTAIN_STOP` deliberately keeps negations: drop either word and the flip below "
        "becomes a restatement, which is the data-loss direction this boundary exists to stop")
    assert (gate.content(NEGATION_FLIP_PAIR[0])
            ^ gate.content(NEGATION_FLIP_PAIR[1])) == frozenset({"no", "not"}), (
        "each side keeps the negation the other one uses, which is why containment fails on "
        "this pair at the set and the raw-token guard never gets the chance to")
    assert not (gate.content(NEGATION_FLIP_PAIR[0]) <= gate.content(NEGATION_FLIP_PAIR[1])
                or gate.content(NEGATION_FLIP_PAIR[1]) <= gate.content(NEGATION_FLIP_PAIR[0])), (
        "neither content set contains the other here, so unlike GUARD_ONLY_NEGATION_PAIR this "
        "pair is refused by containment itself and NOT by the negation guard")
    grow_new, grow_old = TWO_WORD_GROWTH_PAIRS[0]
    assert not gate.same_claim(grow_new, grow_old), (
        "TWO words of its own is over `RESTATE_EXTRA`, so a fact with detail in it is "
        "not refused by the shorter row it grows")
    assert gate.same_claim(grow_old, grow_new), (
        "and the containment really is asymmetric: read the SAME pair the other way, "
        "the shorter text IS contained, so it is the growth that the cap is about")


def test_the_number_pair_the_token_check_would_lose_is_still_written(tree, monkeypatch):
    """Clause 2, end to end: a version row goes to djev and is written.

    The logged P(restated) for this row was 0.0030, so the decision below the shipped
    cutoff is ADD — the same outcome the log recorded on 2026-11-28, with djev asked
    exactly once.
    """
    root = tree
    new, old = OPENCLAW_VERSION_PAIRS[0]
    _pool_row(root, old, category="general")
    fake = _arm(monkeypatch, "noop", Djev(DIFFERENT))
    verdict, decision = gate.gate_write(ENTITY, CAT, new, [], mode_="noop",
                                        now_iso="2026-11-28T06:37:00", source_doc="x.md")
    assert verdict == "add" and decision.reason == "below_threshold", decision.reason
    assert len(fake.calls) == 1 and decision.asked, "djev answers what the rule cannot"
    r = facts._fact_add({"entity": "openclaw", "category": CAT, "fact": new,
                         "source_doc": "x.md"})
    assert r.get("success") and not r.get("skipped"), r


def test_a_negation_flip_reaches_djev_and_is_written(tree, monkeypatch):
    """Clause 2 end to end on the negation side, from the logged pair.

    A pair the rule refuses to answer is decided as it was before the rule existed:
    at a sub-threshold P(restated) it is ADD. The stub returns the sub-threshold
    distribution, so a refusal-to-fire that silently fell through to the old
    `restated` cutoff would be caught here rather than in a week of logs.
    """
    root = tree
    new, old = NEGATION_FLIP_PAIR
    _pool_row(root, old, category="general")
    fake = _arm(monkeypatch, "noop", Djev(SUB_THRESHOLD_RESTATED))
    verdict, decision = gate.gate_write(ENTITY, "debug", new, [], mode_="noop",
                                        now_iso="2026-11-28T06:37:00", source_doc="x.md")
    assert verdict == "add", decision.reason
    assert decision.reason == "below_threshold" and len(fake.calls) == 1


def test_shadow_logs_the_identity_refusal_and_still_writes_the_fact(tree, monkeypatch):
    """Clause 3: mode semantics unchanged for the NEW reason.

    `shadow` was built to log a would-be suppression and write anyway. A reason that
    costs no model call still has to pass through that same branch, and the shipped
    mode branch in `gate_write` is untouched by this change.
    """
    root = tree
    _pool_row(root, LEAK_2026_11_30[1], category=CAT)
    fake = _arm(monkeypatch, "shadow", Djev(RESTATED))
    r = facts._fact_add({"entity": ENTITY, "category": CAT, "fact": LEAK_2026_11_30[0],
                         "source_doc": "projects/lloyd/channel-eval/ai-engineer.md"})
    assert r.get("success") and not r.get("skipped"), "shadow writes"
    # The stored row keeps its place at the top and the shadowed write lands after it —
    # a shadow never removes, which is the whole reason `noop` mode exists.
    assert [f["fact"] for f in _file_facts(root)] == [LEAK_2026_11_30[1],
                                                      LEAK_2026_11_30[0]]
    assert fake.calls == [], "shadow changes who answers, not whether the write lands"
    row, = _log_rows()
    assert (row["mode"], row["reason"], row["applied"], row["verdict"]) == (
        "shadow", gate.RESTATE_REASON, "add", "noop"), row


def test_a_voice_flip_is_refused_with_djev_down(tree, monkeypatch):
    """Clause 3's other edge, and the one that runs NOW.

    `noop` + djev unreachable has always failed open to ADD — that behaviour is
    pinned by `test_a_failing_djev_leaves_the_write_exactly_as_today`, which
    deliberately hands the gate a near-paraphrase the rule cannot answer. A pair the
    rule CAN answer is refused with the engine down, because no engine is on its
    path. That is also why the shipped fail-open node had to be re-pointed at a
    different fixture text: a deterministic rule answers before the failure is ever
    reached, and a node about failing open must ask about something openable.
    """
    root = tree
    _pool_row(root, LEAK_2026_11_30_B[1], category=CAT)

    def dead(state, questions, **kw):
        return None
    monkeypatch.setenv(gate.MODE_ENV, "noop")
    monkeypatch.setattr(djev, "ask_sync", dead)
    r = facts._fact_add({"entity": ENTITY, "category": CAT, "fact": LEAK_2026_11_30_B[0],
                         "source_doc": "projects/lloyd/channel-eval/ai-engineer.md"})
    assert r.get("skipped") and r["verdict"] == "noop", r
    # `_fact_add` answers a human, in the shipped `_noop_result` wording that this
    # round must not touch, and names the row it restates; the MACHINE reason the
    # owed-check reads lives on the log row.
    assert r["reason"].startswith("noop: this entity already holds the same claim"), r
    assert r["restates"]["fact"] == LEAK_2026_11_30_B[1], r
    row, = _log_rows()
    assert row["reason"] == gate.RESTATE_REASON and row["asked"] is False, row


def test_an_identity_refusal_expires_nothing_and_is_the_only_unasked_row_logged(tree,
                                                                                monkeypatch):
    """Clause 3's promise, measured on the store: a NOOP suppresses, never supersedes.

    `noop` under #1487 stamps nothing — no `expired_at`, no `invalid_at` — and the
    rule's verdict is NOOP in every mode, so the pool row it matched must come back
    ACTIVE. `log_decision` also skipped every un-asked decision until #4842; the
    identity refusal is the one exception, because a suppression that wrote no row
    would make the leak look fixed in a log that recorded none of it. The node
    asserts both halves: the refusal IS logged, and the plain `no_candidates` ADD is
    still NOT.
    """
    root = tree
    _pool_row(root, LEAK_2026_11_30_B[1], category=CAT)
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    r = facts._fact_add({"entity": ENTITY, "category": CAT, "fact": LEAK_2026_11_30_B[0],
                         "source_doc": "projects/lloyd/channel-eval/ai-engineer.md"})
    assert r.get("skipped") and r["verdict"] == "noop", r
    assert all(not (f.get("expired_at") or f.get("invalid_at")) for f in _rows()), (
        "the rule must never supersede: clause 1 of #4842 refuses it a target's power")
    assert fake.calls == [], "an un-asked verdict is still an un-asked verdict"
    row, = _log_rows()
    assert row["reason"] == gate.RESTATE_REASON and row["asked"] is False, row
    r2 = facts._fact_add({"entity": ENTITY, "category": CAT,
                          "fact": "Nothing in the pool resembles this sentence at all.",
                          "source_doc": "x.md"})
    assert r2.get("success"), r2
    rows = _log_rows()
    assert len(rows) == 1, "an un-asked ADD still costs the log nothing, as before"


def test_the_four_voice_flip_leaks_the_log_recorded_all_decide_noop(tree, monkeypatch):
    """Clause 4, verbatim: the four logged texts the item names — 2026-11-29, the two
    11-30 rows, 2026-12-04 — replayed as the nightly writes they were and refused.
    Driven through `_fact_add`, so the pool path, the narrow read and the store are
    all in the frame, one category per replay so that narrow view (#4680 clause 6,
    `read_pool=False`) holds exactly one candidate.

    The other two post-landing rows the log holds are asserted in the same loop:
    12-02, which DROPS a word, is refused; 11-28, which SWAPS one, is written. A node
    carrying only the four would pass on a rule that swallowed the entity whole.
    """
    root = tree
    fake = _arm(monkeypatch, "noop", Djev(RESTATED))
    # The census is graded in two layers. Layer one is the rule itself, on all seven
    # rows: six refusals, and the word swap NOT refused. Layer two replays the six
    # refusals as the nightly writes they were; the swap's write-level boundary is
    # `test_the_log_row_that_swapped_a_content_word_is_left_to_djev`, which puts it to
    # a stubbed djev and asserts the ADD the log recorded.
    for i, (new, old, refused, _logged_p) in enumerate(VOICE_FLIP_LEAKS):
        assert gate.same_claim(new, old) is refused, (new, refused)
        if not refused:
            continue
        cat = f"leak{i}"
        _pool_row(root, old, category=cat, n=7)
        r = facts._fact_add({"entity": ENTITY, "category": cat, "fact": new,
                             "source_doc": "projects/lloyd/channel-eval/ai-engineer.md"})
        assert (r.get("skipped"), r["verdict"]) == (True, "noop"), (new, r)
        assert r["restates"]["fact"] == old, (new, r)
        assert [f["fact"] for f in _facts_of(root / ENTITY / f"{ENTITY}-{cat}.md")] == [old], (
            "the restatement never reached the file: only the row it restates is in it",
            new)
    assert fake.calls == [], "six refusals, zero model calls"
    assert all(not (f.get("expired_at") or f.get("invalid_at")) for f in _rows()), (
        "and nothing was expired on the way")


def test_the_log_row_that_swapped_a_content_word_is_left_to_djev(tree, monkeypatch):
    """The rule's own boundary, straight from the log. Six of the seven post-landing
    `Recorded LLM step` writes are refusals; this one — 2026-11-28T19:38, which SWAPS
    `job` for `workflow` — is neither side's subset, so djev still judges it and the
    write lands as the log recorded. If this ever starts refusing, the rule has grown
    past a voice flip into a different claim."""
    root = tree
    swap_new, swap_old = LEAK_2026_11_28_SWAP
    assert gate.content(swap_new) - gate.content(swap_old) == {"workflow"}
    assert gate.content(swap_old) - gate.content(swap_new) == {"job"}
    _pool_row(root, swap_old, category="general")
    fake = _arm(monkeypatch, "noop", Djev(SUB_THRESHOLD_RESTATED))
    verdict, decision = gate.gate_write(ENTITY, CAT, swap_new, [], mode_="noop",
                                        now_iso="2026-11-28T19:38:39", source_doc="x.md")
    assert len(fake.calls) == 1 and decision.reason == "below_threshold", decision.reason
    assert verdict == "add", "written, exactly as the log has it for that row"
    assert gate.RESTATE_REASON not in (decision.reason or "")
    # And the same node proves the cap that the swap does not need: at TWO added
    # words the labelled replay's P rows are still djev's, not the rule's.
    for grow_new, grow_old in TWO_WORD_GROWTH_PAIRS:
        assert not gate.same_claim(grow_new, grow_old), grow_new
def test_the_three_openclaw_version_rows_logged_on_2026_11_28_all_decide_add(tree,
                                                                            monkeypatch):
    """Clause 4, second half: the counter-example, replayed through the real gate.

    All three rows the log recorded at 2026-11-28T06:37 state a version the
    candidate does not, so none may be refused. The first two are the token-Jaccard-1.0
    pair the item names; the third differs from its candidate in both version and
    date. Each reaches djev and is decided by the shipped cutoff at the sub-threshold
    probabilities the log holds (0.0030, 0.0021, 0.0002), which is the ADD the log
    recorded.
    """
    root = tree
    for i, (new, old) in enumerate(OPENCLAW_VERSION_PAIRS):
        _pool_row(root, old, category="general", n=20 + i, entity="openclaw")
    fake = _arm(monkeypatch, "noop", Djev(DIFFERENT))
    for new, old in OPENCLAW_VERSION_PAIRS:
        verdict, decision = gate.gate_write("openclaw", CAT, new, [], mode_="noop",
                                            now_iso="2026-11-28T06:37:00", source_doc="x.md")
        assert verdict == "add", (new, decision.reason)
        assert decision.reason == "below_threshold" and decision.asked, decision
    assert len(fake.calls) == len(OPENCLAW_VERSION_PAIRS)


def test_the_identity_rule_moves_no_shipped_threshold_shortlist_schema_or_mode():
    """Clause: the constants #4842 forbids changing, asserted at their shipped values.

    The item's clause 3 keeps `NOOP_THRESHOLD`, `SHORTLIST_K`, the QUESTION schema and
    option order, and `config.yaml knowledge_graph.write_gate.mode` unchanged in the
    same commit. This rule decides BEFORE djev, so a threshold nudge is not what fixes
    the leak — pinning the numbers here is what keeps a later edit from quietly
    reaching for one instead. The shipped values, from the module and `config.yaml`:
    0.8 / 0.3 / SHORTLIST_K 1 / SHORTLIST_FLOOR 0.30 / POOL_LIMIT 500, mode `noop`,
    and the three options in the order `different`, `restated`, `superseded`.
    """
    assert gate.NOOP_THRESHOLD == 0.8 and gate.UPDATE_THRESHOLD == 0.3
    assert gate.SHORTLIST_K == 1 and gate.SHORTLIST_FLOOR == 0.30
    assert gate.POOL_LIMIT == 500 and gate.TIMEOUT_S == 3.0
    assert list(gate.QUESTION["criteria"]) == ["different", "restated", "superseded"], (
        "option ORDER is part of the frozen schema and the thresholds are calibrated "
        "to it; a voice-flip rule must not need a re-calibration")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["knowledge_graph"]["write_gate"]["mode"] == "noop"
    assert SUB_THRESHOLD_RESTATED["restated"] < gate.NOOP_THRESHOLD, (
        "the pair below is only a valid 'djev decided as today' fixture while it sits "
        "under the cutoff")


def test_the_architecture_page_records_the_identity_rule_and_the_second_cause():
    """Clause 5: the page names the rule, what it ignores, and the unfixed cause.

    Read as a check on the prose, because the next person who edits either side is
    editing from memory. The section must say what the rule drops (articles, the
    copula/auxiliary, the modals), what it keeps (every number, every negation), and
    that it decides WITHOUT djev; and it must carry the second cause's measured
    count — 265 post-landing rows logged `verdict=update` and applied `add`, because
    an UPDATE degrades to ADD under `noop` and the older row is never expired.
    """
    doc = (ROOT / "architecture/knowledge-graph.md").read_text(encoding="utf-8")
    sec = doc.split("### The paraphrase gate")[1].split("### Entity resolution")[0]
    for phrase in ("restated_noop", "same_claim", "without asking djev",
                   "265", "superseded", "_RESTATE_IGNORED"):
        assert phrase in sec, phrase
    assert "every number" in sec and "negation" in sec, "what the rule must keep"
    assert "modal" in sec and "article" in sec, "what the rule ignores"
    # The sentence this node exists to grade, and the one the last review refused. What used
    # to sit here was `assert "test" in sec`, which cannot fail: the substring occurs dozens
    # of times in the section as ordinary prose, so it proved nothing about the row it claimed
    # to name — and the sentence it pointed at then said the 12-04T04:24 row `is still
    # written`, which is the opposite of what `RESTATE_EXTRA = 1` does. So the check is now
    # the claim itself, plus the code the claim has to agree with.
    assert "adds the single content word `test`" in sec, (
        "the section must name the 2026-12-04T04:24 row by what makes it the hard case")
    assert "the rule refuses it" in sec, (
        "and say which way the cap sends it, because `RESTATE_EXTRA = 1` answers this pair")
    assert gate.same_claim(*LEAK_2026_12_04) is True, (
        "the two sentences above are only honest while the code really does refuse the row "
        "they say it refuses — if the cap moves, the page and this node move together")
    assert "is still written" not in sec, (
        "a sentence claiming the newest leak row survives the rule; it does not")
    for needle in ("2026.3.23", "2026.3.2", "beta.2", "beta.3", "should not be"):
        assert needle in sec, f"boundary row the rule must never reach, unnamed on the page: {needle}"
    assert "1.0 under" in sec, (
        "the page has to carry the `tokens()` Jaccard that makes the version rows the "
        "warning case — it is the number that justifies `_ALNUM` over `tokens()`")


def test_the_architecture_page_keeps_the_clauses_an_earlier_item_amended():
    """The same section was amended by #4680 for two review advisories; keep them.

    An edit to the section that drops the cross-category count or the
    `jaccard == 1.0` sentence re-opens work that is already closed, so it is pinned
    against deletion rather than trusted to the diff reader.
    """
    doc = (ROOT / "architecture/knowledge-graph.md").read_text(encoding="utf-8")
    sec = doc.split("### The paraphrase gate")[1].split("### Entity resolution")[0]
    assert "1,159 of the 1,188" in sec, "the restatement-class count #4680 put on the page"
    assert "SHORTLIST_K = 1" in sec and "0.8" in sec, (
        "the sentence saying the thresholds did not move — this round must keep it")
    assert "21 active rows" in sec, "the 21-row figure #4680 recorded, not silently restated"


# ── #5129: the paraphrase-gate section publishes the SHIPPED filter ──────────
#
# The section published #4842's narrower function-word reading — "of the 1,264 post-landing
# writes … 122 were written, at P(restated) between 0.017 and 0.78" and "121 of those 122
# rows differ ONLY in a number" — figures no shipped code reproduces and no test derived, so
# the page and the module docstring could (and did) drift from the rule they describe while
# the suite stayed green. owed-check run 20261212_014853_owedcheck_c3f2 ruled on #5109 owed
# entry 2: re-derive with shipped `content()`/`_RESTATE_IGNORED`, retire the narrower list as
# a published basis. These nodes therefore make each published figure DERIVED — the population
# is recomputed here from the decision-log store with the shipped comparison, and the page has
# to agree with the number the code produces, not with one a person once typed.

#: The bound that ruling fixes: the #4680 landing DATE through the 265 row's own ts.
KG_WINDOW_LO = "2026-11-28"
KG_WINDOW_HI = "2026-12-04T13:13:14.610851+00:00"

#: The landing's clock instant, which the section used to call the bound. It returns a
#: different population, which is the whole reason the 265 could not be reproduced.
KG_LANDING_INSTANT = "2026-11-28T18:35"

#: The committed witness for the 129 rows, in the #5075 store-extract shape.
KG_EXTRACT = "backlog/data/2026-12-04.4842-content-equal-written.jsonl"
KG_EXTRACT_WITNESS = KG_EXTRACT[:-len(".jsonl")] + ".witness.md"

#: One scan per run: the section nodes all ask about the same population.
_KG_POP: dict | None = None


def _kg_fold(text: str) -> str:
    """Collapse the page's hard wraps so a needle can be a phrase, not a line."""
    return re.sub(r"\s+", " ", text)


def _kg_paraphrase_section() -> str:
    """The *The paraphrase gate* section of the REPO page, to its next heading, folded.

    The clause names `### Entity resolution` as the terminator; the repo page has no such
    heading (the section's next is `## What a fact carries`), so the slice ends at whichever
    heading follows — the same span, defined structurally rather than by a name this page does
    not carry.
    """
    doc = (ROOT / "architecture/knowledge-graph.md").read_text(encoding="utf-8")
    rest = doc[doc.index("### The paraphrase gate"):]
    ends = [i for i in (rest.find("\n## ", 10), rest.find("\n### ", 10)) if i > 0]
    return _kg_fold(rest[:min(ends)] if ends else rest)


def _kg_documents() -> list:
    """The store and every rotation of it: live file first, then the monthly gzips."""
    return [LIVE_LOG] + sorted(LIVE_LOG.parent.glob("fact-write-gate-archive-*.jsonl.gz"))


def _kg_rows():
    """Every row of the store and of every rotation of it, parsed, live file first.

    `_kg_scan` keeps its own loop over `_kg_documents()` because the population it counts is a
    single pass with a dozen accumulators; this iterator is for the node that re-measures ONE
    figure against that pass, so the two agree on which bytes were read — the live journal and
    every `fact-write-gate-archive-*.jsonl.gz` — without copying the scan's arithmetic.
    Unparseable lines are the store's own noise and skipped, as the scan skips them, and so is
    any line that is not an object.
    """
    for f in _kg_documents():
        opener = (gzip.open if f.suffix == ".gz" else
                  (lambda p: p.open("rt", encoding="utf-8", errors="replace")))
        with opener(f) as fh:
            for raw in fh:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row


def _kg_numset(text: str) -> set:
    """Numeric tokens the shipped rule keeps: `_ALNUM` ∩ `_DIGIT`."""
    return {tok for tok in gate._ALNUM.findall((text or "").lower())
            if gate._DIGIT.match(tok)}


def _kg_forward_arm_hit(fact: str, cands) -> bool:
    """Some candidate holds the write's content words: the FORWARD arm alone.

    Shipped `same_claim` (agent_mcp/fact_write_gate.py:324) ORs the two arms, so no
    shipped function answers one arm alone and the split has to be recomputed here to
    publish it. Same guard the shipped function applies first — number and negation
    agreement on the RAW tokens — so this is the shipped forward arm and not a looser one.
    """
    new_raw = frozenset(gate._ALNUM.findall((fact or "").lower()))
    new_c = frozenset(w for w in new_raw if w not in gate._RESTATE_IGNORED)
    if not new_c:
        return False
    for cand in cands or []:
        old_raw = frozenset(gate._ALNUM.findall(str(cand.get("fact") or "").lower()))
        old_c = frozenset(w for w in old_raw if w not in gate._RESTATE_IGNORED)
        if not old_c:
            continue
        if not gate._agree_on_numbers_and_negations(new_raw, old_raw):
            continue
        if new_c <= old_c:
            return True
    return False


def _kg_scan(keep_rows: bool = False) -> dict:
    """Recompute the section's population with the SHIPPED comparison, over live + archived.

    Content equality is `gate.content()` set equality against a shortlisted candidate — the
    shipped rule, not #4842's function-word list — and "written" means `applied` is not `noop`,
    the same test the section states. The 265 and the 236 are the two bound variants of the
    UPDATE-applied-as-ADD count over the same window, derived here rather than carried, and so
    are the refusal counts: `refusals[bound]` is `[shipped, forward, reverse_only]` written rows
    at that bound, the shipped figure from `gate.restatement_of` itself.
    """
    global _KG_POP
    if keep_rows or _KG_POP is None:
        require_live_data(LIVE_LOG, "the fact write gate's decision log", kind="file")
        matched = written = nooped = window = num_diff = 0
        noop_rows = restated_noop_rows = 0
        probs: list[float] = []
        high: list[tuple[float, float, str]] = []
        sym_diff: set[str] = set()
        rows: list[dict] = []
        bounds = {b: [0, 0] for b in (KG_WINDOW_LO, KG_LANDING_INSTANT)}
        refusals = {b: [0, 0, 0] for b in bounds}
        for f in _kg_documents():
            opener = (gzip.open if f.suffix == ".gz" else
                      (lambda p: p.open("rt", encoding="utf-8", errors="replace")))
            with opener(f) as fh:
                for raw in fh:
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    ts = row.get("ts")
                    if not isinstance(ts, str) or not (KG_WINDOW_LO <= ts < KG_WINDOW_HI):
                        continue
                    window += 1
                    for bound in bounds:
                        if ts >= bound:
                            if row.get("applied") != "noop":
                                bounds[bound][1] += 1
                                if row.get("verdict") == "update":
                                    bounds[bound][0] += 1
                    if row.get("applied") == "noop":
                        noop_rows += 1
                        if row.get("reason") == gate.RESTATE_REASON:
                            restated_noop_rows += 1
                    else:
                        # The refusal figure the section publishes, measured on EVERY written
                        # row and not only the content-equal ones below: the reverse arm's
                        # rows differ in content by construction, so a scan that filtered on
                        # content equality would silently drop all 253 of them. Shipped
                        # `restatement_of` answers the union; the arms are split by hand.
                        cands = row.get("candidates") or []
                        refused = (gate.restatement_of(row.get("fact") or "", cands)
                                   is not None)
                        forward = _kg_forward_arm_hit(row.get("fact") or "", cands)
                        for bound in bounds:
                            if ts >= bound:
                                refusals[bound][0] += refused
                                refusals[bound][1] += forward
                                refusals[bound][2] += (refused and not forward)
                    fact = row.get("fact") or ""
                    ct = gate.content(fact)
                    if not ct:
                        continue
                    cand = next((c for c in (row.get("candidates") or [])
                                 if gate.content(c.get("fact") or "") == ct), None)
                    if cand is None:
                        continue
                    matched += 1
                    if row.get("applied") == "noop":
                        nooped += 1
                        continue
                    written += 1
                    old = cand.get("fact") or ""
                    if _kg_numset(fact) != _kg_numset(old):
                        num_diff += 1
                    sym_diff |= (ct ^ gate.content(old))
                    ans = (row.get("answers") or {}).get("c0") or {}
                    p = (ans.get("probabilities") or {}).get("restated")
                    if isinstance(p, (int, float)):
                        probs.append(p)
                        if p >= (gate.NOOP_THRESHOLD or 0.8):
                            high.append((p, ans.get("label_mass") or 0.0, ts))
                    if keep_rows:
                        rows.append(row)
        pop = {"window": window, "matched": matched, "written": written, "nooped": nooped,
               "probs": probs, "high": high, "num_diff": num_diff, "sym_diff": sym_diff,
               "bounds": bounds, "refusals": refusals, "noop_rows": noop_rows,
               "restated_noop_rows": restated_noop_rows, "rows": rows}
        if keep_rows:
            return pop
        _KG_POP = pop
    return _KG_POP


def _kg_extract_rows() -> list[dict]:
    path = vault_root() / KG_EXTRACT
    require_live_data(path, "the committed content-equal-written extract", kind="file")
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_the_paraphrase_gate_section_publishes_the_shipped_filter_population():
    """#5129 clause 1. The section's population is what shipped `content()`/`_RESTATE_IGNORED`
    returns over the ruled window — 1,337 content-equal writes, 129 written, 1,208 already
    NOOPed, window and read date inline — and the retired reading is gone from the page.
    Derived here first, so the needles cannot be met by a page typed to match them."""
    pop = _kg_scan()
    sec = _kg_paraphrase_section()
    doc = (ROOT / "architecture/knowledge-graph.md").read_text(encoding="utf-8")
    assert (pop["matched"], pop["written"], pop["nooped"]) == (1337, 129, 1208), pop
    assert pop["window"] == 12506, pop["window"]
    for needle in ("1,337", "**129 were written**", "**1,208**",
                   KG_WINDOW_LO, KG_WINDOW_HI, "re-derived 2026-12-12",
                   "shipped `content()`/`_RESTATE_IGNORED`"):
        assert needle in sec, needle
    # The retired reading is gone from the whole page, and the control that both sides were
    # really read: the new figure is in the section, and the derived counts are non-zero.
    for gone in ("1,264", "122 were written"):
        assert gone not in doc, gone
    assert "1,337" in sec


def test_the_page_says_the_high_probability_writes_were_discarded_not_below_the_cutoff():
    """#5129 clause 2. The old premise was that the class answers BELOW 0.8. It does not:
    P(restated) on the 129 written rows runs to 0.9996, and the seven at or above the shipped
    cutoff were written because `verdict_from()` throws away an answer whose `label_mass` is
    under `LABEL_MASS_FLOOR` before the cutoff is consulted — a different claim, which the page
    now has to make. The already-NOOPed count stays, because that is what the data supports:
    1,208 of the 1,337 never reached a decision at all."""
    pop = _kg_scan()
    sec = _kg_paraphrase_section()
    assert len(pop["probs"]) == pop["written"] == 129
    assert min(pop["probs"]) == pytest.approx(0.005580459, abs=1e-6)
    assert max(pop["probs"]) == pytest.approx(0.999609194, abs=1e-6)
    high = sorted(pop["high"])
    assert len(high) == 7, [(round(p, 4), t) for p, _, t in high]
    assert high[0][0] == pytest.approx(0.883789, abs=1e-5)
    assert high[0][2].startswith("2026-12-01T22:46:56"), high[0]
    assert high[-1][0] == pytest.approx(0.999609, abs=1e-5)
    assert high[-1][2].startswith("2026-11-30T20:38:12"), high[-1]
    assert gate.LABEL_MASS_FLOOR == 0.3 and (gate.NOOP_THRESHOLD or 0.8) == 0.8
    assert all(lm < gate.LABEL_MASS_FLOOR for _, lm, _ in high), high
    for needle in ("0.0056 to 0.9996", "**7**", "**0.8838**", "2026-12-01T22:46:56",
                   "0.999609 at 2026-11-30T20:38:12", "LABEL_MASS_FLOOR = 0.3",
                   "discarded as untrusted, not below the cutoff", "**1,208**",
                   "0.0879 to 0.2991"):
        assert needle in sec, needle
    assert "the class answers *below* 0.8" not in sec


def test_the_number_claim_agrees_with_the_recut_population_and_no_voice_histogram_survives():
    """#5129 clause 3. The section asserted "121 of those 122 rows differ ONLY in a number" and
    attributed a voice-token histogram (`should` 67, `be` 55, `is` 47, `are` 20, `can` 15) to
    those rows. Neither survives the re-cut, and the histogram cannot: the match IS content-set
    equality, so the symmetric difference of content words across the 129 is empty by
    construction, and a frequency list over them measures a different population. The number
    result is structural too — nothing numeric is in `_RESTATE_IGNORED`, so content equality
    settles number agreement without observing it."""
    pop = _kg_scan()
    sec = _kg_paraphrase_section()
    assert pop["num_diff"] == 0 and pop["written"] == 129
    assert pop["sym_diff"] == set(), sorted(pop["sym_diff"])[:10]
    assert not (_kg_numset("released version 2026.3.23 on 2026-03-24")
                & {t.lower() for t in gate._RESTATE_IGNORED})
    assert "0 of the 129 content-equal writes differ from their matched candidate in a number" in sec
    assert "structural" in sec
    for gone in ("121 of those", "`should` (67)", "`be` (55)", "`is`\n(47)", "(47)", "(67)",
                 "(55)", "`are` (20)", "`can` (15)"):
        assert gone not in sec, gone


def test_the_265_count_is_bounded_by_the_landing_date_not_its_clock_time():
    """#5129 clause 4. The 265 rows are `ts >= "2026-11-28"` inside the ruled window; the
    landing's literal clock instant returns **236** over **4,139** written rows, not 265 over
    **4,603**, so the sentence that named the instant introduced a population that does not
    produce its own number. Both bounds derived here from live + archived; the section keeps
    the 265, names the DATE, and records the 236. The sibling witness records the same under
    *Which bound the 265 is pinned to*."""
    sec = _kg_paraphrase_section()
    doc = (ROOT / "architecture/knowledge-graph.md").read_text(encoding="utf-8")
    assert _kg_scan()["bounds"] == {KG_WINDOW_LO: [265, 4603],
                                    KG_LANDING_INSTANT: [236, 4139]}
    assert "**265 rows**" in sec and "**DATE**" in sec and f'"{KG_WINDOW_LO}"' in sec
    assert "**236**" in sec and "**4,139**" in sec and "**4,603**" in sec
    assert KG_LANDING_INSTANT not in sec and KG_LANDING_INSTANT not in doc
    assert "`18:35`" in sec                       # the instant that yields 236, named as such


def test_the_committed_extract_is_the_129_rows_the_section_counts():
    """#5129 clause 5, across the process boundary: repo page → committed vault extract. The
    extract must be exactly the rows the shipped scan returns today (ts for ts), sit under the
    1 MiB witness ceiling at 129 lines / 123,298 bytes, and its `.witness.md` must carry the
    #5075 split — `item:` the landing item, `source_item: 4842` — naming the live store AND all
    three monthly rotations it was read across."""
    rows = _kg_extract_rows()
    assert len(rows) == 129
    path = vault_root() / KG_EXTRACT
    size = len(path.read_bytes())
    assert (len(rows), size) == (129, 123298), (len(rows), size)
    assert size <= 1_048_576                                     # WITNESS_MAX_BYTES
    assert {r["ts"] for r in rows} == {r["ts"] for r in _kg_scan(keep_rows=True)["rows"]}
    assert all(r.get("applied") != "noop" for r in rows)
    front = (vault_root() / KG_EXTRACT_WITNESS).read_text(encoding="utf-8").split("---\n")[1]
    for key in ("item: 5129", "source_item: 4842",
                f"artifact: {KG_EXTRACT}", "extracted_from:",
                "fact-write-gate-archive-202609", "202610", "202611"):
        assert key in front, key
    assert str(LIVE_LOG) in front                                # names the live store
    wm = (vault_root() / KG_EXTRACT_WITNESS).read_text(encoding="utf-8")
    assert "print(f'{matched} matches / {kept} written')" in wm
    assert "1337" in wm and "129" in wm


def test_the_paraphrase_section_sells_the_refusals_both_shipped_arms_derive():
    """#5146: the section's restatement-refusal figure becomes the one the shipped rule derives.

    What was wrong: `architecture/knowledge-graph.md` closed the rule's own section with "over the
    post-landing log it refuses 549 of 4,603 written rows", and no test derived either number. 549
    is what the FORWARD arm alone (`new_c <= old_c`) returns; `same_claim` has been two arms since
    #4842's own amend `f7faebe6f` ("the reverse arm, because the two newest leak nights ADD a
    word"), which reached HEAD inside that item's squashed landing `f05e36521` — so the shipped
    function (`restatement_of`, in agent_mcp/fact_write_gate.py) refuses **802** of those same **4,603**
    written rows, 253 more, every one of them the reverse arm. The sentence's framing was wrong in
    the same breath: the rule landed at 2026-12-04T13:37:34Z, AFTER the window's own upper bound
    `2026-12-04T13:13:14.610851+00:00`, so it refused nothing IN that log — 0 of the 12,506 rows
    carry `restated_noop` and all 7,903 NOOP rows carry djev's own `restated p=…` — which is why
    the re-cut sentence says REPLAYED and a reader can no longer go hunting for rows that never
    existed. Both bounds are re-derived here twice: once through the shared `_kg_scan` counters and
    once through `gate.restatement_of` called directly over `_kg_rows()` — every row of the files
    `_kg_documents()` lists, the live journal and each monthly rotation — the two agreeing. The
    numbers stay pinnable because the window's upper bound is a timestamp in the
    past: the live journal only gains rows ABOVE it, and rotation moves them into an archive this
    scan also reads. If a retention sweep ever deletes an archive holding these rows the derived
    counts fall and this node goes red, which is the honest outcome — the figure would no longer be
    measurable, not a smaller one.
    """
    pop = _kg_scan()
    sec = _kg_paraphrase_section()

    # Twice the same measure, by two routes, before the page is consulted at all. The second one
    # calls the shipped function directly — the scan's own counters must agree with it.
    direct_written = {KG_WINDOW_LO: 0, KG_LANDING_INSTANT: 0}
    direct_refused = {KG_WINDOW_LO: 0, KG_LANDING_INSTANT: 0}
    for row in _kg_rows():
        ts = row.get("ts")
        if not isinstance(ts, str) or not (KG_WINDOW_LO <= ts < KG_WINDOW_HI):
            continue
        if row.get("applied") == "noop":
            continue
        for bound in direct_written:
            if ts >= bound:
                direct_written[bound] += 1
                if gate.restatement_of(row.get("fact") or "",
                                       row.get("candidates") or []) is not None:
                    direct_refused[bound] += 1
    assert direct_written == {KG_WINDOW_LO: 4603, KG_LANDING_INSTANT: 4139}, direct_written
    assert direct_refused == {KG_WINDOW_LO: 802, KG_LANDING_INSTANT: 746}, direct_refused
    assert {b: v[1] for b, v in pop["bounds"].items()} == direct_written, pop["bounds"]
    assert {b: v[0] for b, v in pop["refusals"].items()} == direct_refused, pop["refusals"]

    # The arm split, and the two bounds' figures the re-cut sentence has to carry. [shipped,
    # forward, reverse-only] — the split is a partition on both bounds by construction.
    assert pop["refusals"] == {KG_WINDOW_LO: [802, 549, 253],
                               KG_LANDING_INSTANT: [746, 511, 235]}, pop["refusals"]
    for bound, (shipped, forward, reverse_only) in pop["refusals"].items():
        assert forward + reverse_only == shipped, bound
        assert forward <= shipped and reverse_only <= shipped, bound
    assert gate.RESTATE_EXTRA == 1, "the page states the cap; the page must state the shipped one"

    # The replay claim, measured rather than asserted in prose: nothing in this window was ever
    # refused by this rule, because the rule postdates the window.
    assert pop["window"] == 12506 and pop["noop_rows"] == 7903, pop["window"]
    assert pop["restated_noop_rows"] == 0, "the window predates the rule; see its landing instant"

    # The retired sentence is gone: the old figure as a whole-refusal count, and the one-arm rule
    # text that contradicted the shipped `same_claim` and the section's own boundary rows.
    assert "refuses 549 of 4,603" not in sec
    assert "One direction only" not in sec

    # And the replacement carries THESE derived numbers, formatted as the page writes them —
    # assembled from the measurements above, so a figure that drifts fails here rather than
    # agreeing with a hand-typed copy of itself.
    shipped, forward, reverse_only = pop["refusals"][KG_WINDOW_LO]
    assert f"refuses **{shipped} of {direct_written[KG_WINDOW_LO]:,} written rows**" in sec, shipped
    assert f"**{direct_refused[KG_LANDING_INSTANT]}**" in sec
    assert f"**{direct_written[KG_LANDING_INSTANT]:,}**" in sec
    assert f"**{forward}**" in sec and f"**{reverse_only}**" in sec
    assert "`RESTATE_EXTRA = 1`" in sec and "read 2026-12-12" in sec
    # 549 survives — named as the forward arm alone, with the reverse arm's 253 stated beside it.
    assert "the forward arm (`new_c ⊆ old_c`) reaches on its own" in sec
    assert "adds the other" in sec
    # Both shipped arms are now on the page, matching `same_claim`'s two disjuncts.
    assert "`new_c ⊆ old_c`" in sec and "`old_c ⊆ new_c`" in sec
    # And the replay is labelled one, with its own measured evidence.
    assert "rows in the window carry `restated_noop`" in sec
    assert f"**{pop['noop_rows']:,}** NOOP rows" in sec

