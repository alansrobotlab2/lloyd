"""entity-resolution-sweep.py — the rules that stop a name-shape match from
becoming a merge, and the guards around --apply."""
import ast
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "scripts" / "memory"))
from app.kg_store import KGStore, parse_fact_file  # noqa: E402
SWEEP = ROOT / "scripts" / "memory" / "entity-resolution-sweep.py"
_spec = importlib.util.spec_from_file_location("ers_test", SWEEP)
ers = importlib.util.module_from_spec(_spec); sys.modules["ers_test"] = ers; _spec.loader.exec_module(ers)
# The REAL gate module, bound here so a test that swaps a stub into
# `sys.modules["entity_semantic_gate"]` cannot move this name with it. The sweep resolves
# it by name at call time, which is what lets those stubs work; the durability tests need
# the module a subprocess would actually find, where no stub exists.
import entity_semantic_gate as esg  # noqa: E402


class FakeGate:
    def __init__(self, answers):        # {(variant, canonical): "SAME"|"REVIEW"}
        self.answers, self.asked = answers, []
    def verdict(self, a, b):
        self.asked.append((a, b))
        return {"decision": self.answers.get((a, b), "REVIEW"), "judges": {"fake": {"verdict": "x", "reason": "r"}}}


# ── canonical selection ──────────────────────────────────────────────────────

def test_canonical_prefers_degree_then_title_over_slug():
    deg = {"Nightly Reflection": 9, "nightly-reflection": 2}
    assert ers.pick_canonical(list(deg), deg, set(deg)) == "Nightly Reflection"
    deg = {"Nightly Reflection": 3, "nightly-reflection": 3}
    assert ers.pick_canonical(list(deg), deg, set(deg)) == "Nightly Reflection"

def test_bare_noun_is_no_longer_preferred_over_the_suffixed_form():
    # the old rule 1 absorbed `Alfie pipeline` into `Alfie` regardless of use
    deg = {"Alfie": 1, "Alfie pipeline": 6}
    assert ers.pick_canonical(list(deg), deg, set(deg)) == "Alfie pipeline"

def test_is_slug():
    assert ers._is_slug("nightly-reflection") and ers._is_slug("worker_queue")
    assert not ers._is_slug("Nightly Reflection") and not ers._is_slug("vLLM") and not ers._is_slug("alfie")


# ── decisions ────────────────────────────────────────────────────────────────

def test_suffix_never_auto_merges_on_shape_even_with_zero_degree():
    ok, why = ers.decide_merge("SUFFIX_SAFE", "Intel", ["Intel", "Intel Pipeline"], {"Intel": 0, "Intel Pipeline": 0})
    assert ok is False and "semantic gate" in why

def test_case_and_punct_still_auto_merge():
    assert ers.decide_merge("CASE", "vLLM", ["vLLM", "vllm"], {"vLLM": 3, "vllm": 0})[0] is True
    assert ers.decide_merge("PUNCT", "SWE-Bench", ["SWE-Bench", "SweBench"], {})[0] is True


def _edges(pairs):
    return [{"source": s, "target": t, "type": "mentions", "expired_at": None} for s, t in pairs]

def test_build_plan_routes_suffix_through_the_gate():
    dirs = {"Intel", "Intel Pipeline", "Morning Briefing", "Morning Briefing System", "vLLM", "vllm"}
    gate = FakeGate({("Morning Briefing System", "Morning Briefing"): "SAME",
                     ("Intel Pipeline", "Intel"): "REVIEW"})
    plan = ers.build_plan(_edges([("Intel", "Nvidia"), ("Morning Briefing", "Alan")]), dirs, gate=gate)
    safe = {c["canonical"]: c for c in plan["safe_merges"]}
    amb = {c["canonical"]: c for c in plan["ambiguous"]}
    assert "Morning Briefing" in safe and safe["Morning Briefing"]["decision"].startswith("SUFFIX_JUDGED")
    assert safe["Morning Briefing"]["gate"]["Morning Briefing System"]["decision"] == "SAME"
    assert "Intel" in amb and "review" in amb["Intel"]["decision"]
    assert "vLLM" in safe and safe["vLLM"]["tier"] == "CASE"
    assert plan["gate_stats"] == {"asked": 2, "same": 1, "review": 1}
    assert sorted(gate.asked) == [("Intel Pipeline", "Intel"), ("Morning Briefing System", "Morning Briefing")]

def test_without_a_gate_every_suffix_cluster_is_review():
    plan = ers.build_plan([], {"Intel", "Intel Pipeline", "vLLM", "vllm"}, gate=None)
    assert [c["canonical"] for c in plan["safe_merges"]] == ["vLLM"]
    assert [c["tier"] for c in plan["ambiguous"]] == ["SUFFIX_SAFE"]

def test_tiers_filter_demotes_excluded_tiers():
    plan = ers.build_plan([], {"vLLM", "vllm", "SWE-Bench", "SweBench"}, allowed_tiers={"CASE"})
    assert [c["tier"] for c in plan["safe_merges"]] == ["CASE"]
    assert "excluded by --tiers" in plan["ambiguous"][0]["decision"]

def test_junk_entities_never_enter_a_cluster():
    plan = ers.build_plan([], {"server.py", "Server.PY", "vLLM", "vllm"})
    assert [c["canonical"] for c in plan["safe_merges"]] == ["vLLM"]


# ── #4183: the high-value gate on the gate-approved suffix path ──────────────

def _post_training_edges(post_training: int, pipeline: int):
    """The 2026-11-16 cluster expressed as edges: `Post-Training` at degree 172
    and `Post-Training Pipeline` at 3, both meeting `Alan`."""
    return _edges([("Post-Training", "Alan")] * post_training
                  + [("Post-Training Pipeline", "Alan")] * pipeline)


def test_over_gate_suffix_cluster_never_reaches_safe_merges():
    """#4183 clauses 1 and 2. `Post-Training`(172) + `Post-Training Pipeline`(3)
    is 175 combined, over HIGH_VALUE_GATE = 150. A unanimous SAME from the
    semantic gate must not mark it SAFE: it belongs in the hand-review queue with
    `high-value` in its decision, the way CASE/PUNCT already refuse at that width."""
    gate = FakeGate({("Post-Training Pipeline", "Post-Training"): "SAME"})
    plan = ers.build_plan(_post_training_edges(172, 3), set(), gate=gate,
                          allowed_tiers=None)
    assert plan["safe_clusters"] == 0 and plan["safe_merges"] == []
    row = next(r for r in plan["ambiguous"] if r["canonical"] == "Post-Training")
    assert row["tier"] == "SUFFIX_SAFE"
    assert "high-value" in row["decision"], row["decision"]
    assert row["gate"]["Post-Training Pipeline"]["decision"] == "SAME"


def test_high_value_flag_survives_a_restricted_tier_set():
    """#4183: the flag has to be there at any `--tiers` setting. The daily #48 run
    passes `--tiers CASE,PUNCT`, which used to overwrite the decision with
    "tier SUFFIX_SAFE excluded by --tiers", so the reviewer of section A saw
    neither the 175-fact width nor that the gate had agreed."""
    gate = FakeGate({("Post-Training Pipeline", "Post-Training"): "SAME"})
    plan = ers.build_plan(_post_training_edges(172, 3), set(), gate=gate,
                          allowed_tiers=["CASE", "PUNCT"])
    row = next(r for r in plan["ambiguous"] if r["canonical"] == "Post-Training")
    assert "high-value" in row["decision"], row["decision"]


def test_at_gate_suffix_still_merges_and_over_gate_case_punct_still_refuse():
    """#4183 clause 3: the two behaviours that must not move. 147 + 3 is exactly
    HIGH_VALUE_GATE = 150, which is not over the gate, so a unanimous SAME suffix
    cluster still auto-merges on the gate's word; and CASE/PUNCT at 400 + 300 with
    both variants non-zero still refuse, as they did before this change."""
    gate = FakeGate({("Post-Training Pipeline", "Post-Training"): "SAME"})
    plan = ers.build_plan(_post_training_edges(147, 3), set(), gate=gate,
                          allowed_tiers=None)
    assert plan["safe_clusters"] == 1
    assert plan["safe_merges"][0]["decision"].startswith("SUFFIX_JUDGED")

    assert ers.decide_merge("CASE", "vLLM", ["vLLM", "vllm"],
                            {"vLLM": 400, "vllm": 300})[0] is False
    assert ers.decide_merge("PUNCT", "SWE-Bench", ["SWE-Bench", "SweBench"],
                            {"SWE-Bench": 400, "SweBench": 300})[0] is False


# ── aliases: an approved suffix merge must be routable ───────────────────────

def test_apply_writes_the_approved_suffix_alias(tmp_path):
    """A merge this plan approved gets its alias whatever its tier. Suffix
    aliases used to be dropped as `noise` even for merges the sweep had just
    performed, so the extractor recreated the variant on its next pass."""
    st = KGStore(tmp_path / "kg.sqlite")
    plan = {"safe_merges": [{"canonical": "Morning Briefing", "tier": "SUFFIX_SAFE",
                             "merges": [{"variant": "Morning Briefing System", "subtier": "SUFFIX_SAFE"}]}]}
    ers.apply_merges(plan, st, tmp_path / "facts", rebuild_aliases=False, existing_dirs=set())
    assert st.aliases.resolve("morning briefing system") == "Morning Briefing"
    assert st.aliases.resolve("Morning Briefing System") == "Morning Briefing"
    assert st.aliases.for_canonical("Morning Briefing")[0]["kind"] == "suffix"
    st.close()


def test_rebuild_aliases_prunes_inherited_suffix_noise(tmp_path):
    st = KGStore(tmp_path / "kg.sqlite")
    st.entities.register("legacy noise"); st.entities.register("Kept"); st.entities.register("KEPT")
    st.aliases.set("legacy noise system", "legacy noise", kind="suffix", origin="legacy")
    st.aliases.set("KEPT", "Kept", kind="case", origin="legacy")
    ers.apply_merges({"safe_merges": []}, st, tmp_path / "facts", rebuild_aliases=True,
                     existing_dirs={"legacy noise", "Kept"})
    assert st.aliases.resolve("legacy noise system") is None   # suffix-only difference → noise
    assert st.aliases.resolve("KEPT") == "Kept"                # case-only variants are legitimate
    st.close()


def test_is_alias_noise_rule():
    assert ers._is_alias_noise("legacy noise system", "legacy noise")
    assert not ers._is_alias_noise("VLLM", "vLLM")
    assert not ers._is_alias_noise("swe-bench", "SWE Bench")


# ── baseline guard ───────────────────────────────────────────────────────────

def test_degraded_reason():
    assert ers.degraded_reason(2, 7260) is not None
    # This line pins the coarse guard's KNOWN BLIND SPOT, not a calibrated limit
    # (#5344). 3,789 is the disk-verified active-edge count the store was rebuilt to
    # after the 2026-08-22 destruction (`memory/vault-maintenance/
    # vault-maintenance-2026-09-03.md`: "6,368 edges total, 3,789 active"), against the
    # 7,260 floor of the day before — ratio 0.5219, above DEGRADED_FRACTION, so the
    # severe-loss trip PASSES the only partial loss on record. (The 4,029 figure in
    # `knowledge/ai/2026-08-22-entity-graph-incident.md` gives 0.5550 and passes too.)
    # Do not "fix" this by re-tuning the fraction: `active_edges` fell on 0 of the 85
    # nightly readings 2026-09-23..2026-12-20, so every value in (0, 1) fits every
    # observation ever taken here and the number is unidentifiable, which is exactly why
    # the sensitive rung is a band on the nightly CHANGE, owed on #5344.
    assert ers.degraded_reason(3789, 7260) is None
    # #1557 replaced `assert ers.degraded_reason(5, 0) is None  # no baseline yet →
    # nothing to compare`. That assertion pinned the hole: with `baseline <= 0`
    # returning None first, a missing or unparseable graph-baseline.json disarmed
    # the guard for the whole run — and `update_baseline` bootstraps
    # `baseline := active` before the guard is consulted, so the run never learns.
    # 2026-09-22 is that run on disk: baseline_active_edges 0, 30 merges applied,
    # 0 edges rewritten, safety reading "not degraded".
    # An empty store refuses with no baseline to measure against, and the message
    # names the graph as empty/unmeasurable rather than calling it healthy.
    reason = ers.degraded_reason(0, 0)
    assert reason is not None, "a 0-edge store must never be measurable as healthy"
    assert "empty or unmeasurable" in reason
    assert "--allow-degraded" in reason
    # The refusal is a fact about the store, not about the file: it stands with a
    # baseline on disk too, and it does not stand just because the floor is gone.
    assert ers.degraded_reason(0, 50_837) is not None
    # ...until #2968 closed this line, and the two halves are now named rather than
    # defaulted. `degraded_reason(5, 0)` reads the signature's DEFAULT `measured=True`,
    # and a MEASURED floor of 0 keeps #1557's answer: the file is there, it parses, the
    # count is a statement about the store rather than an absence. Since #5344 neither
    # writer can produce that 0 — the bootstrap needs a positive count and
    # `record_damage_floor` refuses one — so a recorded 0 now means a hand-edit or a
    # file that predates the freeze. What changed is the half that default cannot reach: with no
    # measured floor the COMPARISON is missing, and an apply on a store its own guard
    # could not verify is the 2026-09-22 shape. Both classes are pinned by name because
    # that default is the one way left to disarm the guard by forgetting an argument —
    # `guard_vacuity.py` carries `baseline_zero` as BLOCK and `recorded_zero_baseline` as
    # PASS, and `tests/test_guard_vacuity.py` runs both against this function.
    assert ers.degraded_reason(5, 0) is None       # a MEASURED zero floor: labelled, not refused
    no_floor = ers.degraded_reason(5, 0, measured=False)
    assert no_floor is not None, \
        "a non-empty store with no measured floor reads as healthy again (#2968)"
    assert "could not run" in no_floor and "--allow-degraded" in no_floor


def test_safety_record_labels_an_unmeasured_guard_apart_from_a_clean_one():
    """`not degraded` and `unmeasured` were the same string on the report that
    moved 30 fact dirs (#1557); they are now different labels, and the store's own
    count rides with them."""
    measured = ers.safety_record(True, False, None, {}, None, active_edges=50_908)
    assert measured["degraded_graph"] == "not degraded"
    assert measured["active_edges"] == 50_908
    assert measured["baseline_measured"] is True
    unmeasured = ers.safety_record(True, False, None, {}, None,
                                   active_edges=0, measured=False)
    assert unmeasured["degraded_graph"] != "not degraded"
    assert unmeasured["degraded_graph"].startswith("unmeasured")
    assert unmeasured["active_edges"] == 0
    assert unmeasured["baseline_measured"] is False
    # an explicit override outranks the label: a bypass is never reported as a
    # guard that simply could not see
    bypassed = ers.safety_record(True, True, None, {}, "graph is empty or unmeasurable",
                                 active_edges=0, measured=False)
    assert bypassed["degraded_graph"] == "bypassed: --allow-degraded"

def test_update_baseline_bootstraps_an_absent_floor_and_never_revises_one(tmp_path):
    """#5344 clause 1's mechanism at the writer itself: the floor is frozen once written.

    #3221 made this function a max-ratchet so a reference that stopped being rewritten
    could not drift below a growing store; #5344 took the ratchet out, because the run
    that is judged by the floor must not be the run that moves it. The first two
    assertions are #3221's own (an absent file gets seeded, a lower count never lowers
    it); the third is the new half — a count ABOVE the floor leaves the file untouched,
    which is what a nightly apply that reads its own store now does to it, which is
    nothing. The fourth says a seeded floor carries no `event` key, so a reader can tell
    a seed from a restore, which is the ruling owed on #5344.
    """
    p = tmp_path / "b.json"
    assert ers.update_baseline(100, p) == 100, "an absent floor must still bootstrap"
    seeded = p.read_bytes()
    assert "event" not in json.loads(seeded), \
        "a seed that reads like a restore destroys the seed/restore distinction"
    assert ers.update_baseline(50, p) == 100
    assert ers.load_baseline(p) == 100
    assert ers.update_baseline(5_000, p) == 100, \
        ("the floor ratcheted up to 5,000, so the guarded run rewrote its own reference "
         "(#3221's ratchet, superseded by #5344)")
    assert p.read_bytes() == seeded, "the file changed even though the count did not"
    assert ers.update_baseline(0, tmp_path / "empty.json") == 0, \
        ("a bootstrap from a 0-edge store would write a floor backup-graph.sh refuses "
         "with no route back")
    assert not (tmp_path / "empty.json").exists()


def test_damage_floor_writer_requires_restore_event_and_date(tmp_path):
    """#5344 clause 2: only a named restore event may write, or revise, a damage floor.

    The provenance is the clause, so the rejections are as load-bearing as the write:
    an event that defaults to the run's own clock, or a date that is free text, leaves a
    floor that reads as restore-backed without a restore behind it. The last two
    assertions check that this writer CAN revise a positive floor — it is the one route
    that may, and a freeze that also froze the restore route would strand every real
    recovery behind `--allow-degraded`.
    """
    path = tmp_path / "graph-baseline.json"
    with pytest.raises(TypeError):
        ers.record_damage_floor(2, path)                       # event/date are required
    with pytest.raises(ValueError, match="restore event"):
        ers.record_damage_floor(2, path, event="   ", event_date="2026-12-21")
    with pytest.raises(ValueError, match="ISO date"):
        ers.record_damage_floor(2, path, event="restore-drill", event_date="yesterday")
    with pytest.raises(ValueError, match="backup-graph.sh"):
        ers.record_damage_floor(0, path, event="restore-drill", event_date="2026-12-21")
    assert not path.exists(), "a rejected write left a floor on disk"

    assert ers.record_damage_floor(
        7260, path, event="restore-drill-2026-12-21",
        event_date="2026-12-21") == 7260
    written = json.loads(path.read_text())
    assert written["active_edges"] == 7260
    assert written["event"] == "restore-drill-2026-12-21"
    assert written["event_date"] == "2026-12-21"
    # `backup-graph.sh` prints this key beside its counts, so the writer keeps it.
    dt.datetime.fromisoformat(written["recorded_at"])

    # The named action is the exception to the freeze: a seeded positive floor moves
    # for a restore, and the seed's provenance is replaced by the event's.
    seeded = tmp_path / "seeded.json"
    assert ers.update_baseline(76_100, seeded) == 76_100
    assert ers.record_damage_floor(3_789, seeded, event="re-derivation-2026-09-03",
                                   event_date="2026-09-03") == 3_789
    assert ers.load_baseline(seeded) == 3_789


def test_recording_a_floor_from_the_cli_writes_the_file_the_guard_reads(tmp_path):
    """#5344 clause 2 across the process boundary: `--record-damage-floor` lands where
    `--apply` looks, and a bad date is a usage error rather than a floor.

    This is the seam the function-level node cannot see. The guard opens
    `<out-dir>/graph-baseline.json` while the module's own `BASELINE_PATH` is derived
    from the default out-dir, so an action that wrote the constant would record a floor
    into a file nothing compares against whenever `--out-dir` is overridden — which is
    every test here and every off-default run a person makes while repairing a store. A
    drill that silently recorded into the wrong file is worse than no drill. So the
    middle block runs `--apply` over the fixture store against the file the CLI just
    wrote, and the run has to refuse on 7,260 — proof the two commands agree on one path.

    The loop at the end is the two usage refusals: no event named, and a count of 0. Both
    exit 2 with argparse's usage error and neither may disturb the standing floor.
    """
    out = tmp_path / "out"; out.mkdir()
    floor = out / "graph-baseline.json"
    root, db = _tree(tmp_path)

    def cli(*extra):
        return subprocess.run(
            [sys.executable, str(SWEEP), "--out-dir", str(out), *extra],
            capture_output=True, text=True, timeout=120)

    r = cli("--record-damage-floor", "7260",
            "--floor-event", "restore-drill-2026-12-21",
            "--floor-event-date", "2026-12-21")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Damage floor recorded" in r.stdout, r.stdout
    assert floor.exists(), (
        "the floor landed somewhere other than the out-dir the guard reads:\n" + r.stdout)
    written = json.loads(floor.read_text())
    assert written["active_edges"] == 7260
    assert written["event"] == "restore-drill-2026-12-21"
    assert written["event_date"] == "2026-12-21"

    # A recorded floor of 7,260 is what the NEXT apply compares against — the drill's
    # number is the reference, not the store's own count at that moment. This is the leg
    # that closes the boundary: `--apply` has to open the file `--record-damage-floor`
    # wrote and refuse on the fixture's 2 active edges against it. `_run` supplies the
    # flags that make it a real guarded apply (`--facts-dir`, `--db`, `--out-dir`,
    # `--no-gate`, `--tiers CASE,PUNCT`) and `floor=None` leaves the CLI's bytes alone
    # instead of re-seeding them. An earlier draft passed `--store`, a flag this script
    # does not define, so argparse exited 2 on a usage error and the leg cleared on
    # `returncode != 0` without ever reaching the guard — the vacuous-guard shape this
    # item exists to remove, reproduced inside its own test.
    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 3, f"a 2-edge store passed the 7,260 floor the CLI recorded:\n{got}"
    assert "REFUSING --apply" in got, got
    assert "recorded baseline 7,260" in got, (
        "the refusal did not name the floor the CLI had just written, so the two "
        "commands are not reading one file:\n" + got)
    assert (root / "vllm").exists(), "the refused apply moved fact dirs"

    for bad, why in ((("--record-damage-floor", "7260"), "no event named"),
                     (("--record-damage-floor", "0", "--floor-event", "drill",
                       "--floor-event-date", "2026-12-21"), "a zero count")):
        bad_run = cli(*bad)
        assert bad_run.returncode == 2, f"{why}: exit {bad_run.returncode}\n{bad_run.stderr}"
        assert "--record-damage-floor" in bad_run.stderr, f"{why}: {bad_run.stderr}"
        assert json.loads(floor.read_text())["active_edges"] == 7260, (
            f"{why}: the rejected call overwrote the standing floor")


# ── end to end on a temp tree ────────────────────────────────────────────────

def _tree(tmp_path, edges: int = 2):
    """The mergeable fixture tree; `edges=0` is the 2026-09-22 store — the same
    entities and fact dirs, no graph under them, so every degree is 0."""
    root = tmp_path / "facts"
    for name in ("vLLM", "vllm", "Intel", "Intel Pipeline"):
        d = root / name; d.mkdir(parents=True)
        fm = {"type": "facts", "entity": name, "category": "state",
              "facts": [{"entity": name, "fact": f"{name} exists.", "confidence": 0.9, "category": "state"}]}
        (d / f"{name}-state.md").write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - state\n")
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    for n in ("vLLM", "vllm", "Intel", "Intel Pipeline"):
        st.entities.register(n)
    if edges >= 1:
        st.edges.add({"source": "vLLM", "target": "Ray", "type": "mentions"}, origin="test")
    if edges >= 2:
        st.edges.add({"source": "vllm", "target": "Ray", "type": "mentions"}, origin="test")
    st.close()
    return root, db

def _write_floor(out, active, raw=None):
    """Plant `<out>/graph-baseline.json` in the shape a test is about.

    `raw=` writes bytes verbatim, which is how the file is made UNPARSEABLE: a garbage
    string is not a count, and handing one to the count branch would test the wrong one.
    """
    (out / "graph-baseline.json").write_bytes(
        raw if raw is not None else
        json.dumps({"active_edges": active,
                    "recorded_at": "2026-01-01T00:00:00+00:00"}).encode())
    return out / "graph-baseline.json"


def _live_edges(db):
    """The number the guard compares: `len(st.edges.active())`, as `main` computes it."""
    st = KGStore(db)
    try:
        return len(st.edges.active())
    finally:
        st.close()


def _seed_floor(out, db):
    """Seed `<out>/graph-baseline.json` at the store's own count, for the nodes that do
    NOT go through `_run` — the ones calling `ers.main()` in process and `_run_tz`.

    They never had a floor file either; they need one now because #2968 made an apply
    without a floor refuse, and a node measuring something else (a gate cache path, a
    kill mid-transaction, one stamp per run) must not spend its assertion on the guard.
    """
    return _write_floor(out, _live_edges(db))



def _run(root, db, out, *extra, floor="auto", tiers="CASE,PUNCT"):
    """Run the sweep against the fixture. `floor` is the state of graph-baseline.json.

    `tiers` is what gets passed as `--tiers`, and since #4197 it cannot simply be left
    out of an apply: `--apply` with no `--tiers` now refuses, because that argv used to
    mean "merge every tier", SUFFIX_SAFE included. The default is the nightly #48 form,
    `CASE,PUNCT`, so the ~39 apply fixtures below keep exercising the merge path instead
    of the new refusal. That costs no coverage here: `--no-gate` is hardcoded two lines
    down, so no SUFFIX_SAFE cluster in this file is ever SAFE, and the tier set the flag
    could re-admit was already exactly the mechanical ones — `decide_merge` lets
    CASE/PUNCT/IDENTICAL through on shape alone and nothing else does, while
    `classify_pair` returns IDENTICAL only for `a == b`, which no fixture here builds
    (every name pair it writes is distinct). `tiers=None` reaches the omitted state,
    which is the argv #4197 refuses; another set exercises a tier restriction directly.

    `"auto"` (the default for `floor`) seeds the floor with THIS store's own live count when the file
    is not already there. That is what the first night on a fresh install leaves behind:
    `update_baseline` bootstraps an absent file at the count it just read. It does NOT
    track the store any more — #3221 put a max-ratchet on every apply past the guard and
    #5344 took it off — so a floor that predates growth legitimately sits BELOW the store
    it guards, and a floor seeded at the store's count sits at it only until the store
    moves. That is why a node states the floor it wants instead of inferring it from the
    counts. Seeding is also why the apply fixtures already in this file are untouched by
    #2968 instead of every one of them refusing on a file none of them ever wrote. It is NOT
    `--allow-degraded`: the guard still runs, so a fixture that goes on to DELETE edges
    from that store still refuses. `floor=None` leaves the file exactly as the test left
    it (usually absent), which is how a node reaches the unmeasured state; `floor=<int>`
    records a specific count.
    """
    if floor == "auto":
        if not (out / "graph-baseline.json").exists():
            _write_floor(out, _live_edges(db))
    elif floor is not None:
        _write_floor(out, floor)
    cmd = [sys.executable, str(SWEEP), "--facts-dir", str(root), "--db", str(db),
           "--out-dir", str(out), "--no-gate", *extra]
    if tiers is not None:
        cmd += ["--tiers", tiers]      # `tiers=None` reaches the omitted state (#4197)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)

def test_apply_refuses_on_a_degraded_graph(tmp_path):
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    (out / "graph-baseline.json").write_text(json.dumps({"active_edges": 10000}))
    r = _run(root, db, out, "--apply")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "REFUSING --apply" in r.stdout
    assert (root / "vllm").exists()                       # nothing moved
    st = KGStore(db)
    assert st.aliases.resolve("vllm") is None             # nothing rewritten
    st.close()
    # the override is explicit
    r2 = _run(root, db, out, "--apply", "--allow-degraded")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert not (root / "vllm").exists()

def test_apply_refuses_a_store_with_no_active_edges_even_with_no_baseline(tmp_path):
    """#1557, the shape that already fired. `entity-merges-applied-2026-09-22-
    20260922T204831Z.json` records `store_before.edges_active: 0` and no
    `graph-baseline.json` on disk, and the guard answered `baseline <= 0 → None`:
    30 fact dirs moved, 0 edges rewritten, and the report's own `safety` block said
    `"not degraded"`. The store's own count refuses now, so losing the baseline
    file can no longer disarm the check — the 09-22 run came from
    `--apply --tiers CASE,PUNCT` under `SUPERVISOR_PROCESS_NAME=lloyd-mcp` with no
    `--allow-degraded` in its argv, which is what makes an automated refusal the
    behaviour that matters here."""
    root, db = _tree(tmp_path, edges=0); out = tmp_path / "out"; out.mkdir()
    assert not (out / "graph-baseline.json").exists(), "the fixture seeded the very file that went missing"

    r = _run(root, db, out, "--apply")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "REFUSING --apply" in r.stdout
    assert "empty or unmeasurable" in r.stdout, r.stdout
    assert "[no baseline on disk before this run" in r.stdout, r.stdout
    assert (root / "vllm").exists()                          # no fact dir moved
    assert (root / "Intel Pipeline").exists()
    assert not list(out.glob("entity-merges-applied-*.json"))   # nothing claimed an apply
    st = KGStore(db)
    assert st.aliases.resolve("vllm") is None                 # nothing rewritten
    st.close()

    # the override stays explicit — and says which store it overrode for
    r2 = _run(root, db, out, "--apply", "--allow-degraded")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    safety = _applied_report(out)["safety"]
    assert safety["active_edges"] == 0, safety
    assert safety["baseline_measured"] is False, safety
    assert safety["degraded_graph"] == "bypassed: --allow-degraded", safety

def test_a_usable_floor_leaves_the_guard_exactly_as_it_was(tmp_path):
    """#2968 clause 4: the tightening is one window wide, and both directions of the
    measured path are byte-for-byte the old behaviour — including the numbers the live
    nightly job actually runs with.

    The acceptance check for this item is that task #48's `--apply --tiers CASE,PUNCT`
    gains NO new precondition while `graph-baseline.json` exists, and the pair that
    matters is the live one: `{"active_edges": 50152}` recorded by the run before last,
    20,000 active edges is below half of that and still refuses, 50,152 against itself
    is at the floor and still applies. Both are asserted at the function first, because
    those are the exact counts, and then end to end on the fixture, because the exit
    code and the untouched store are what the job sees:

      * 2 active edges against a recorded floor of 5 refuses — below
        `DEGRADED_FRACTION`, the case #917 shipped and unchanged by this round;
      * 2 active edges against a floor of 2 applies, with the alias actually rewritten.

    The `measured=True` on the function calls is the point of the node rather than
    decoration: it is what a caller holding a readable floor passes, and the answers are
    the ones from before #2968, which is how the change stays a narrowing and not a
    rewrite.
    """
    assert ers.degraded_reason(20_000, 50_152, measured=True) is not None, (
        "20,000 edges against the live recorded 50,152 stopped refusing, so a wiped "
        "graph would merge again")
    assert ers.degraded_reason(50_152, 50_152, measured=True) is None, (
        "a store exactly at its floor no longer applies, which is a new precondition "
        "for the nightly job")
    assert ers.degraded_reason(60_000, 50_152, measured=True) is None, (
        "growth above the floor refuses, which would strand every healthy night")

    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    live = _live_edges(db)
    _write_floor(out, live + 3)                       # 2 of 5: below half
    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 3, f"a degraded store stopped refusing:\n{got}"
    assert "REFUSING --apply" in got
    assert "graph is degraded" in got, \
        "this must be the #917 shrink refusal, not the new #2968 one"
    assert "could not run" not in got, "a MEASURED floor must not take the new branch"
    assert list(out.glob("entity-merges-applied-*.json")) == []
    assert (root / "vllm").exists()

    _write_floor(out, live)                           # at the floor
    r2 = _run(root, db, out, "--apply", floor=None)
    assert r2.returncode == 0, f"a store at its own floor was refused (#2968 widened " \
        f"the guard past its window):\n{r2.stdout}{r2.stderr}"
    assert "guard unmeasured" not in r2.stdout, "a readable floor must read as measured"
    assert not (root / "vllm").exists(), "the apply did not do its work"
    st = KGStore(db)
    assert st.aliases.resolve("vllm") is not None
    st.close()
    assert json.loads((out / "graph-baseline.json").read_text())["active_edges"] == live, (
        "a measured floor was rewritten by a run that did not need to bootstrap it")


def test_a_dry_run_under_a_missing_floor_is_untouched(tmp_path):
    """#2968 clause 3: only the apply half changed.

    A dry-run over the same store with the same absent floor still exits 0, still prints
    the `guard unmeasured` note, still writes its plan, and writes no apply report — so an
    operator or a job inspecting a store whose floor was lost can still read the plan,
    and the fresh-install route (one dry-run seeds the floor the next apply compares
    against) is intact. Refusing a READ would be the failure mode #1557 already named for
    the empty store, and it stays closed.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, floor=None)                       # no --apply
    got = r.stdout + r.stderr
    assert r.returncode == 0, f"a dry-run with no floor now refuses, which blocks the " \
        f"one route that re-seeds it:\n{got}"
    assert "guard unmeasured" in got
    assert "REFUSING" not in got
    assert list(out.glob("entity-merges-applied-*.json")) == [], "a dry-run wrote a report"
    assert list(out.glob("entity-merges-*.jsonl")), "the dry-run wrote no plan to read"
    assert (root / "vllm").exists(), "a dry-run moved a fact dir"
    st = KGStore(db)
    assert st.aliases.resolve("vllm") is None, "a dry-run rewrote an alias"
    st.close()
    assert json.loads((out / "graph-baseline.json").read_text())["active_edges"] == 2, (
        "the dry-run stopped seeding a floor it could not read, which removes the "
        "fresh-install route #2968's fix direction asks to keep workable")


def test_a_store_with_edges_and_no_baseline_file_refuses_the_apply(tmp_path):
    """#2968 clause 1, end to end. This is the node #1557 pinned as `returncode == 0`
    with `safety.degraded_graph` starting `unmeasured`, and it is the node that inverts:
    an apply whose guard could not run no longer runs.

    Three floor states are one window and each gets its own run below — absent,
    present-but-unparseable, valid JSON carrying no positive count — because
    `load_baseline` answers 0 for all three and the guard answered `None` for all three.
    `degraded_reason` on its own cannot tell them apart and no longer has to: `main`
    passes the PATH down, so the refusal says WHICH of the three it found, which is the
    difference between restoring last night's copy and re-seeding a file that was wrong.

    What did not change matters as much as what did. The run still prints the
    `guard unmeasured` note, so whoever reads the log sees the same line whether the job
    applied under #1557 or refused under #2968 — the signal that was already there, now
    attached to a refusal instead of a success. And nothing is touched in any of the
    three: the apply this guard let through moved 30 fact dirs, rewrote 0 edges and wrote
    `entity-merges-applied-2026-09-22-20260922T204831Z.json` while in exactly this state.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    assert _live_edges(db) == 2, "positive control: this fixture must HOLD edges, or every " \
        "run below is the empty-store branch, which refused already under #1557"

    for label, raw in (("absent", None),
                       ("unparseable", b'{"active_ed'),
                       ("no positive count", b'{"active_edges": 0}')):
        (out / "graph-baseline.json").unlink(missing_ok=True)
        if raw is not None:
            (out / "graph-baseline.json").write_bytes(raw)
        r = _run(root, db, out, "--apply", floor=None)
        got = r.stdout + r.stderr
        assert r.returncode == 3, f"{label}: an unmeasured apply exited {r.returncode}, not " \
            f"the guard\'s 3 (#917 keeps one exit code for every guard reason):\n{got}"
        assert "REFUSING --apply" in got, label
        assert "graph-baseline.json" in got, \
            f"{label}: the refusal did not name the path it could not read"
        assert "could not run" in got, \
            f"{label}: the refusal blamed the graph instead of the missing comparison"
        assert "guard unmeasured" in got, label
        assert list(out.glob("entity-merges-applied-*.json")) == [], \
            f"{label}: a refused apply wrote a report"
        assert (root / "vllm").exists(), f"{label}: a refused apply moved a fact dir"
        st = KGStore(db)
        assert st.aliases.resolve("vllm") is None, f"{label}: a refused apply rewrote an alias"
        st.close()
        # A refusal does not write the floor it could not read (owed 1): ratcheting it
        # would leave a damaged count as the new floor AND re-arm `backup-graph.sh`,
        # which reads this same file.
        left = out / "graph-baseline.json"
        assert (raw is None and not left.exists()) or left.read_bytes() == raw, \
            f"{label}: the refusal rewrote the floor file it was refusing on"


def test_an_unmeasured_apply_bootstraps_the_floor_only_once_it_applied(tmp_path):
    """The ordering #2968 moved. `main` used to bootstrap the floor on the line after
    `baseline_measured` and some fifty lines BEFORE the guard, so an unmeasured run wrote
    its own count into `graph-baseline.json` and then compared itself against it: the
    guard no-opped, the damaged count became the permanent floor (rule 3\'s own "records
    the damage as the new normal"), and `backup-graph.sh`, which reads the same file, was
    re-armed from the damaged store by that one night. The bootstrap now sits past the
    decision, and `baseline_measured` is still computed from the file as it was BEFORE
    this run wrote one (#1557\'s load-bearing order, and what lets a report tell these
    routes apart afterwards).

    Three routes, and the flag separates the two that write:

    * a refusal writes no floor at all;
    * an apply bypassed with `--allow-degraded` DOES seed it — that count is an accepted
      one, and a permanently absent file strands every following night behind the same
      refusal, which is the state #1395 recorded. Whether even that seeding should be
      suppressed is owed 1\'s ruling; this node pins which way the shipped code went, so a
      later change here is a decision and not drift.
    * a dry-run still seeds it, unchanged, and that is the deliberate fresh-install route:
      one run without `--apply` and the next apply has a floor to compare against.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    floor = out / "graph-baseline.json"

    r = _run(root, db, out, "--apply", floor=None)
    assert r.returncode == 3, r.stdout + r.stderr
    assert not floor.exists(), "the refusal still ratcheted the floor to its own count"

    r2 = _run(root, db, out, "--apply", "--allow-degraded", floor=None)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    rep = json.loads(sorted(out.glob("entity-merges-applied-*.json"))[-1].read_text())
    assert rep["safety"]["baseline_measured"] is False, rep["safety"]
    assert rep["safety"]["degraded_graph"].startswith("bypassed"), rep["safety"]
    assert json.loads(floor.read_text())["active_edges"] == 2

    floor.unlink()
    # The count here is read from the store, not quoted: the bypassed apply above
    # succeeded, so one of the fixture's two edges is now aliased and no longer active.
    r3 = _run(root, db, out, floor=None)                       # no --apply: a dry-run
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert "guard unmeasured" in r3.stdout
    assert json.loads(floor.read_text())["active_edges"] == _live_edges(db) == 1, \
        "the dry-run no longer seeds the floor, which removes the fresh-install route"

def test_a_measured_apply_above_its_floor_leaves_the_floor_byte_identical(tmp_path):
    """#5344 clause 1: an ordinary apply never revises the damage floor upward.

    This supersedes the former max-ratchet assertion by name. The store starts above
    the seeded floor and the apply retires an edge, but the guard's reference must be
    byte-for-byte identical afterward, including its original event/date provenance.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    live = _live_edges(db)
    assert live == 2, "positive control: this node needs the store ABOVE its floor"
    _write_floor(out, live - 1)
    seeded = (out / "graph-baseline.json").read_bytes()

    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 0, f"an apply holding more edges than its floor refused:\n{got}"
    assert "guard unmeasured" not in got, "a readable floor must read as measured"
    assert (out / "graph-baseline.json").read_bytes() == seeded
    assert _live_edges(db) == 1, "the apply must actually retire the aliased edge"
    rep = json.loads(sorted(out.glob("entity-merges-applied-*.json"))[-1].read_text())
    assert rep["safety"]["active_edges"] == 2, rep["safety"]
    assert rep["baseline_active_edges"] == live - 1, rep


def test_a_measured_apply_below_its_floor_never_lowers_the_floor(tmp_path):
    """Rule 3's (b) as #5344 left it: a leak cannot lower the floor, and since the
    freeze neither direction moves it at all.

    The store holds 2 active edges and the floor says 3 — above the store, but inside
    `DEGRADED_FRACTION`, so this apply is legal rather than a refusal. That is the case
    #3221 called a ratchet question and #5344 answered by taking the writer away:
    `update_baseline` bootstraps an absent file only, so the floor is left byte-for-byte
    as found, `recorded_at` included. Read beside
    `test_a_measured_apply_above_its_floor_leaves_the_floor_byte_identical`, which is the
    other half, the pair says an ordinary apply moves this reference in NEITHER
    direction — a leak cannot lower it to meet the damage, and growth cannot raise it to
    meet the store.

    The comparison the guard made is pinned from both sides: the run prints
    `Baseline:        3 active edges (now 2)`, and the report carries
    `baseline_active_edges: 3` beside `safety.active_edges: 2`.

    What this node does NOT pin, stated so the next reader does not look for it here:
    `update_baseline`'s return value, which on this route is never read — a measured
    floor means the call is skipped, so a kept floor and a returned floor are the same
    number. The bootstrap's return is pinned on the unmeasured route, in
    `test_an_unmeasured_apply_bootstraps_the_floor_only_once_it_applied`.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _write_floor(out, 3)
    seeded = (out / "graph-baseline.json").read_bytes()
    assert _live_edges(db) == 2, "positive control: the store must sit BELOW the seeded floor"

    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 0, f"an apply above half its floor was refused:\n{got}"
    assert not (root / "vllm").exists(), "the apply did not do its work"
    assert re.search(r"Baseline:\s+3 active edges \(now 2\)", got), (
        "the printed comparison is not the pre-run floor against the store's count:\n" + got)

    assert (out / "graph-baseline.json").read_bytes() == seeded, (
        "the floor moved DOWN. Rule 3 (b): a slow leak has to leave the higher reference "
        "standing or the guard is measuring itself")
    rep = json.loads(sorted(out.glob("entity-merges-applied-*.json"))[-1].read_text())
    assert rep["baseline_active_edges"] == 3, rep
    assert rep["safety"]["active_edges"] == 2, rep["safety"]
    assert rep["safety"]["baseline_measured"] is True, rep["safety"]


def test_severe_loss_below_half_frozen_floor_refuses_apply(tmp_path):
    """#5344 clause 3: freezing the floor did not disarm the coarse severe-loss trip.

    The floor here is a FROZEN one in the new shape — written by a named restore event,
    100 active edges, while the store holds 2 — so this node checks the two halves
    together: the freeze holds the reference at the restore's count, and TRIP 3 still
    refuses at 2 of 100 (ratio 0.02, against `DEGRADED_FRACTION` 0.5). The refusal names
    the floor it compared, and the frozen file is left byte-for-byte as the restore
    wrote it, because a refusal that "helpfully" re-seeded the floor would re-arm the
    very guard that just fired.

    The other side of the trip — a store inside the fraction, so legal — is
    `test_a_measured_apply_below_its_floor_never_lowers_the_floor`, and the fact that the
    fraction passes the 2026-08-22 loss at 0.5219 is pinned in `test_degraded_reason`.
    """
    root, db = _tree(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    floor = out / "graph-baseline.json"
    floor.write_text(json.dumps({
        "active_edges": 100,
        "recorded_at": "2026-01-01T00:00:00+00:00",
        "event": "restore-drill-2026-01-01",
        "event_date": "2026-01-01",
    }, indent=2))
    seeded = floor.read_bytes()

    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 3, f"a 2-of-100 store passed the severe-loss trip:\n{got}"
    assert "REFUSING --apply" in got
    assert "graph is degraded" in got
    assert "below 50% of the recorded baseline 100" in got, (
        "the refusal does not name the frozen floor it compared:\n" + got)
    assert floor.read_bytes() == seeded, (
        "the refused run revised the restore-recorded floor")
    assert (root / "vllm").exists(), "a refused apply moved fact dirs"


def test_empty_store_refuses_with_floor_present_or_absent(tmp_path):
    """#5344 clause 4: TRIP 1 is its own named trip and never becomes a fresh floor.

    Both halves matter. With no floor the run cannot compare anything, and with a floor
    it can still refuse — the empty store is a fact about the store, not a missing file
    (#1557). In neither case does the refused run leave a floor behind or move the one it
    found: an empty store that seeded `{"active_edges": 0}` would make
    `backup-graph.sh` refuse every later backup, and one that seeded the store's own
    count from a damaged store is the 2026-09-22 self-reference.
    """
    for present in (False, True):
        case = tmp_path / str(present)
        root, db = _tree(case, edges=0)
        out = case / "out"
        out.mkdir()
        seeded = None
        if present:
            seeded = _write_floor(out, 100).read_bytes()

        r = _run(root, db, out, "--apply", floor=None)
        got = r.stdout + r.stderr
        ctx = f"floor_present={present}"
        assert r.returncode == 3, f"{ctx}: an empty store applied anyway:\n{got}"
        assert "REFUSING --apply" in got, ctx
        assert "empty or unmeasurable" in got, (
            f"{ctx}: TRIP 1 did not name the empty store: {got}")
        assert (root / "vllm").exists(), f"{ctx}: a refused apply moved fact dirs"
        if present:
            assert (out / "graph-baseline.json").read_bytes() == seeded, ctx
        else:
            assert not (out / "graph-baseline.json").exists(), (
                f"{ctx}: a refused run seeded a floor from an empty store")


def test_a_refused_apply_leaves_the_floor_it_compared_byte_identical(tmp_path):
    """#3221 clause 3: putting the ratchet back did not give a refused run a pen.

    `update_baseline` now runs on the apply path whatever the floor says, so the only
    thing keeping a refusal from writing the floor is its POSITION — the call sits past
    the `return 3`. The absent-file half of that is already pinned by
    `test_an_unmeasured_apply_bootstraps_the_floor_only_once_it_applied` and
    `test_a_store_with_edges_and_no_baseline_file_refuses_the_apply`; what nothing
    covered is a refusal over a floor that EXISTS and reads fine, which is the route
    this change actually puts at risk — ratcheting there would re-arm `backup-graph.sh`
    from a damaged store on the very night that noticed the damage.

    Three refusals, each asserted on the file's BYTES rather than its parsed count,
    because a rewrite is exactly what a count comparison can hide:

    * a shrink below `DEGRADED_FRACTION` — #917's branch;
    * an empty store whose floor still says 10,000 — #1557's branch, with the floor
      readable, which the shipped node for that shape does not have;
    * an unparseable floor — #2968's branch.
    """
    pop = tmp_path / "pop"; pop.mkdir()
    root, db = _tree(pop); out = pop / "out"; out.mkdir()
    floor = out / "graph-baseline.json"

    _write_floor(out, 10_000)                      # 2 live edges: far below half of it
    seeded = floor.read_bytes()
    r = _run(root, db, out, "--apply", floor=None)
    got = r.stdout + r.stderr
    assert r.returncode == 3, f"the shrink stopped refusing:\n{got}"
    assert "graph is degraded" in got, got
    assert floor.read_bytes() == seeded, \
        "the shrink refusal ratcheted the floor to the damaged count"

    bad = b'{"active_ed'
    floor.write_bytes(bad)
    r2 = _run(root, db, out, "--apply", floor=None)
    got2 = r2.stdout + r2.stderr
    assert r2.returncode == 3, f"the unmeasured floor stopped refusing:\n{got2}"
    assert "could not run" in got2, got2
    assert floor.read_bytes() == bad, \
        "the unparseable-floor refusal rewrote the file it was refusing on"

    emp = tmp_path / "emp"; emp.mkdir()
    eroot, edb = _tree(emp, edges=0); eout = emp / "out"; eout.mkdir()
    efloor = eout / "graph-baseline.json"
    _write_floor(eout, 10_000)
    eseek = efloor.read_bytes()
    r3 = _run(eroot, edb, eout, "--apply", floor=None)
    got3 = r3.stdout + r3.stderr
    assert r3.returncode == 3, f"the empty store stopped refusing:\n{got3}"
    assert "empty or unmeasurable" in got3, got3
    assert efloor.read_bytes() == eseek, (
        "the empty-store refusal touched the floor, which is the 2026-09-22 apply "
        "writing its own baseline and then re-arming the backup guard from it")
    assert (eroot / "vllm").exists() and (eroot / "Intel Pipeline").exists()


def test_a_dry_run_bootstraps_an_absent_floor_and_never_ratchets_one_it_read(tmp_path):
    """#3221 clause 4: the dry-run half is bootstrap-only, in both directions.

    The design call behind this round's contract: the apply is the only run that can
    damage the store, so it is the only run that may move the reference the store is
    then measured against. `scripts/maintenance/corpus_shape.py` names that
    self-reference as #543's failure — "a baseline the run it judges rewrites" — and a
    ratcheting dry-run would put it back on the read-only half, which the nightly job
    runs first every night. The comment at the dry-run's return says the same thing;
    this node is what makes that comment checkable.

    Both halves, on one store:

    * a floor this run READS is left byte-for-byte alone even though the store has
      outgrown it — the one state in which a ratcheting dry-run would have written;
    * no floor at all is still bootstrapped. `test_a_dry_run_under_a_missing_floor_is_
      untouched` pins that route for a store nobody seeded; the two together are the
      whole of the dry-run's relationship with the file, and the bootstrap is what
      re-arms `backup-graph.sh` the morning after that unit refuses for want of a
      reference.

    Neither run may apply anything, so the alias assertions ride along: the clause is
    "read-only stays read-only", and the floor file is the one thing a read could
    otherwise turn into a write.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    floor = out / "graph-baseline.json"
    live = _live_edges(db)

    _write_floor(out, live - 1)                    # a floor the store has outgrown
    seeded = floor.read_bytes()
    r = _run(root, db, out, floor=None)            # no --apply
    got = r.stdout + r.stderr
    assert r.returncode == 0, f"a dry-run over a stale floor refused:\n{got}"
    assert "REFUSING" not in got
    assert list(out.glob("entity-merges-applied-*.json")) == [], "a dry-run wrote a report"
    assert (root / "vllm").exists(), "a dry-run moved a fact dir"
    assert floor.read_bytes() == seeded, (
        "the dry-run raised a floor it read, so the run that only looks has become the "
        "writer of the reference the apply judges itself against")
    assert json.loads(floor.read_text())["active_edges"] == live - 1

    floor.unlink()
    r2 = _run(root, db, out, floor=None)
    got2 = r2.stdout + r2.stderr
    assert r2.returncode == 0, f"the fresh-install bootstrap is gone:\n{got2}"
    assert "guard unmeasured" in got2, got2
    assert json.loads(floor.read_text())["active_edges"] == live == 2, (
        "a dry-run with nothing to read no longer seeds a floor, which is #1395's "
        "permanent-refusal state: the next apply refuses and only a dry-run can fix it")


def test_apply_writes_aliases_and_stamps_the_ledger(tmp_path):
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (root / "vllm").exists() and (root / "vLLM" / "vLLM-state.md").exists()
    assert (root / "Intel Pipeline").exists()                          # suffix cluster untouched
    st = KGStore(db)
    assert st.aliases.resolve("vllm") == "vLLM"
    assert st.aliases.for_canonical("vLLM")[0]["kind"] == "case"
    st.close()
    reports = list(out.glob("entity-merges-applied-*.json")); assert len(reports) == 1
    rep = json.loads(reports[0].read_text())
    assert rep["ledger"]["argv"] and rep["ledger"]["pid"] and "cwd" in rep["ledger"]
    # ["CASE", "PUNCT"] since #4197: `_run` now spells `--tiers CASE,PUNCT` (the nightly
    # #48 argv), where it used to spell nothing and the report echoed all three. The
    # field is an echo of the run's own width, so it follows the argv; the omitted-flag
    # case that used to produce all three is refused before it can report, and the all-
    # tiers value itself is pinned by explicit argv in
    # `test_explicit_suffix_tier_still_merges_the_gate_approved_cluster` and
    # `test_the_bare_dry_run_still_classifies_a_suffix_cluster_as_safe`.
    assert rep["tiers_allowed"] == ["CASE", "PUNCT"]
    assert Path(rep["store_backup"]).exists()
    assert json.loads((out / "graph-baseline.json").read_text())["active_edges"] == 2
    # the plan carries the suffix cluster as review, with the reason
    plans = [q for q in out.glob("entity-merges-*.jsonl") if not q.is_symlink()]
    assert len(plans) == 1 and (out / "entity-merges-latest.jsonl").resolve() == plans[0].resolve()
    assert rep["plan_file"] == str(plans[0])
    plan_lines = [json.loads(l) for l in plans[0].read_text().splitlines() if l.strip()]
    amb = [c for c in plan_lines if c["status"] == "AMBIGUOUS"]
    assert amb and "semantic gate" in amb[0]["decision"]


# ── the facts_idx rows a merge leaves behind (#996) ─────────────────────────
#
# `apply_merges` moves the variant's fact files into the canonical dir and then
# reindexes the paths it touched. The index is derived from the markdown, so the
# one thing that must follow a move is the row that named the path BEFORE the
# move: while it stays live (`expired_at IS NULL AND invalid_at IS NULL`) any
# coverage/fragmentation query that filters on live rows still counts a variant
# that has genuinely been merged away.

def _applied_index(tmp_path):
    """The `_tree` harness, indexed BEFORE the merge, with one nested variant
    subdir, run through one `--no-gate --apply`.

    Two things the plain harness lacks and this needs:

    * an index that predates the apply — nothing in the sweep indexes first, and
      on the live store the indexer has already run, so the rows the merge has
      to retire are already there;
    * `<variant>/<sub>/<file>.md` — the nested variant dir the merge moves at its
      nested-subdir loop. A full reindex walks one level per entity dir, so this
      file is indexed by path instead, which is how such a row reaches the live
      index at all (an incremental writer indexes the paths it is named).

    Returns (root, db, live rows before the apply, live Intel rows before it).
    """
    root, db = _tree(tmp_path)
    nested = root / "vllm" / "experiments"
    nested.mkdir(parents=True)
    fm = {"type": "facts", "entity": "vllm", "category": "experiment",
          "facts": [{"entity": "vllm", "fact": "vllm scanned a run.",
                     "confidence": 0.9, "category": "experiment"}]}
    (nested / "scan.md").write_text(
        f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# vllm - experiment\n")
    st = KGStore(db)
    st.facts_idx.reindex(root=root)                            # before any sweep runs
    st.facts_idx.update_file(nested / "scan.md", root=root)    # as a writer would
    before, intel_before = _live_rows(st), _intel_rows(st)
    st.close()
    out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    return root, db, before, intel_before


def _live_rows(st):
    """(entity, file_path) for every live facts_idx row."""
    return {(r["entity"], r["file_path"]) for r in st.conn.execute(
        "SELECT entity, file_path FROM facts_idx "
        "WHERE expired_at IS NULL AND invalid_at IS NULL")}


def test_apply_leaves_no_live_index_row_pointing_at_a_deleted_path(tmp_path):  # clause 1
    root, db, _, _ = _applied_index(tmp_path)
    st = KGStore(db)
    orphans = sorted((r["entity"], r["file_path"]) for r in st.conn.execute(
        "SELECT entity, file_path FROM facts_idx "
        "WHERE expired_at IS NULL AND invalid_at IS NULL")
        if not (root / r["file_path"]).exists())
    st.close()
    assert orphans == []


def test_apply_retires_the_variant_but_keeps_the_facts_counted(tmp_path):  # clause 2
    root, db, _, _ = _applied_index(tmp_path)
    st = KGStore(db)
    rows = _live_rows(st)
    st.close()
    assert sum(1 for e, _ in rows if e == "vLLM") >= 1          # retirement, not emptying
    assert sum(1 for e, _ in rows if e == "vllm") == 0


def _intel_rows(st):
    """Full live row tuples for the two entity dirs the plan never merged
    ('Intel' and 'Intel Pipeline'), so a fix that over-reaches past the paths
    this merge moved — retiring by entity name, or wiping the table — fails
    here on content and not just on presence."""
    return sorted(tuple(r) for r in st.conn.execute(
        "SELECT entity, file_path, category, fact FROM facts_idx "
        "WHERE expired_at IS NULL AND invalid_at IS NULL "
        "AND file_path LIKE 'Intel%'").fetchall())


def test_apply_does_not_touch_the_rows_of_an_unmerged_entity(tmp_path):  # clause 3
    root, db, before, intel_before = _applied_index(tmp_path)
    assert ("Intel Pipeline", "Intel Pipeline/Intel Pipeline-state.md") in before
    st = KGStore(db)
    intel_after = _intel_rows(st)
    st.close()
    assert len(intel_before) == 2, intel_before                  # both live going in
    assert intel_after == intel_before                           # entity AND file_path unchanged


def test_apply_retires_nested_variant_subdir_rows_without_keeping_the_variant(tmp_path):  # clause 4
    root, db, before, _ = _applied_index(tmp_path)
    assert ("vllm", "vllm/experiments/scan.md") in before         # the row the loop must retire
    st = KGStore(db)
    rows = _live_rows(st)
    st.close()
    assert ("vllm", "vllm/experiments/scan.md") not in rows
    assert ("vLLM", "vLLM/experiments/scan.md") in rows           # moved, and renamed in the index
    assert (root / "vLLM/experiments/scan.md").exists()
    assert not [p for e, p in rows if e == "vllm"]


def test_apply_rewrites_edges_and_records_revertable_pairs(tmp_path):
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    rep = json.loads(next(out.glob("entity-merges-applied-*.json")).read_text())
    pairs = rep["edge_rewrites"]["vllm"]
    assert len(pairs) == 1
    st = KGStore(db)
    # the variant's edge is expired and folded onto the canonical's existing one
    assert st.edges.active(either="vllm") == []
    assert len(st.edges.active(either="vLLM")) == 1
    old_id, new_id = pairs[0]
    assert st.edges.by_id(old_id)["expired_at"] and "merge" in st.edges.by_id(old_id)["expired_reason"]
    # history survives: the pre-merge edge is still readable
    assert st.edges.by_id(old_id)["source"] == "vllm"
    st.close()


def test_apply_is_one_transaction(tmp_path, monkeypatch):
    """A failure partway through the merge leaves the store untouched."""
    import importlib.util as _iu
    spec = _iu.spec_from_file_location("ers_txn", SWEEP)
    mod = _iu.module_from_spec(spec); sys.modules["ers_txn"] = mod; spec.loader.exec_module(mod)
    root, db = _tree(tmp_path)
    st = KGStore(db)
    plan = mod.build_plan(st.edges.active(), {d.name for d in root.iterdir()}, allowed_tiers=["CASE"])
    boom = [0]
    def explode(*a, **k):
        boom[0] += 1
        raise RuntimeError("kill -9 equivalent")
    monkeypatch.setattr(st.edges, "rewrite_endpoint", explode)
    with pytest.raises(RuntimeError):
        mod.apply_merges(plan, st, root, False, existing_dirs={d.name for d in root.iterdir()})
    assert boom[0] == 1
    assert st.aliases.resolve("vllm") is None       # the alias write rolled back too
    assert len(st.edges.active(either="vllm")) == 1
    assert (root / "vllm").exists()                 # files never moved
    st.close()


# ── merged facts carry the canonical's tag, and remember where they came from ─

def test_retag_fact_file_rewrites_entity_and_stamps_origin(tmp_path):
    f = tmp_path / "Inner Voice-state.md"
    fm = {"type": "facts", "entity": "Inner Voice System", "category": "state",
          "facts": [{"entity": "Inner Voice System", "fact": "two-brain critique"},
                    {"entity": "Inner Voice", "fact": "already canonical"}]}
    f.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# old body\n")
    assert ers.retag_fact_file(f, "Inner Voice System", "Inner Voice") == 2
    out = yaml.safe_load(f.read_text().split("---")[1])
    assert out["entity"] == "Inner Voice"
    assert out["facts"][0]["entity"] == "Inner Voice" and out["facts"][0]["merged_from"] == "Inner Voice System"
    assert "merged_from" not in out["facts"][1]
    assert "**Entity:** Inner Voice" in f.read_text()
    assert ers.retag_fact_file(f, "Inner Voice System", "Inner Voice") == 0   # idempotent

def test_apply_leaves_no_contamination_behind(tmp_path):
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    merged = yaml.safe_load((root / "vLLM" / "vLLM-state.md").read_text().split("---")[1])
    tags = {f["entity"] for f in merged["facts"]}
    assert tags == {"vLLM"}, tags
    assert any(f.get("merged_from") == "vllm" for f in merged["facts"])
    sys.path.insert(0, str(ROOT / "scripts" / "memory")); import kg_hygiene
    assert kg_hygiene.contamination(root)["dirs"] == 0


def test_two_dry_runs_on_one_day_keep_both_plans(tmp_path):
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    assert _run(root, db, out).returncode == 0
    import time; time.sleep(1.1)
    assert _run(root, db, out).returncode == 0
    plans = [q for q in out.glob("entity-merges-*.jsonl") if not q.is_symlink()]
    assert len(plans) == 2, "a second dry-run must not overwrite the first plan"


# ── #475: an apply has to be attributable, and the guard has to survive it ───
#
# #475's acceptance is checked with SQL against the alias table, and two of its
# clauses asked for things the apply path could not produce however many clean
# applies ran: rows carried no `report_path`, and the report carried counts but
# not the state of the two switches built to stop a 2026-09-03 repeat.

VOICE = {"Voice-Loop", "Voice Pipeline", "voice"}


def _applied_report(out: Path) -> dict:
    reports = sorted(out.glob("entity-merges-applied-*.json"))
    assert reports, "the apply wrote no report"
    return json.loads(reports[-1].read_text())


def test_apply_stamps_the_apply_report_into_every_alias_row(tmp_path):
    """"Which run said this surface means that entity" must be answerable from
    the store itself. `Aliases.set` has always taken a `report_path`; the sweep's
    apply call site never passed one, so
    `SELECT COUNT(*) FROM aliases WHERE report_path IS NOT NULL` stayed 0 even
    after a perfect apply — #475 clause 1 could never go green."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    st = KGStore(db)
    try:
        row = next((a for a in st.aliases.for_canonical("vLLM") if a["surface"] == "vllm"), None)
    finally:
        st.close()
    assert row is not None and row["origin"] == "sweep"
    assert row["report_path"], "an apply-origin alias row with no report behind it"
    rep = Path(row["report_path"])
    assert rep.is_file(), f"alias provenance points at a report that does not exist: {rep}"
    assert json.loads(rep.read_text())["alias_provenance"]["report_path"] == str(rep)


def test_apply_report_records_the_switches_and_what_it_applied(tmp_path):
    """The 2026-09-03 apply fused 151 entities and left no record that it ran
    with the protections off. The report now has to say so itself, because a
    reader who cannot tell a guarded apply from a bypassed one cannot audit it."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    (out / "graph-baseline.json").write_text(json.dumps({"active_edges": 10_000}))
    r = _run(root, db, out, "--apply", "--allow-degraded")
    assert r.returncode == 0, r.stdout + r.stderr
    rep = _applied_report(out)
    assert rep["safety"]["allow_degraded"] is True
    assert rep["safety"]["degraded_graph"] == "bypassed: --allow-degraded"
    assert rep["safety"]["no_gate"] is True          # _run always passes --no-gate
    assert rep["safety"]["gate_verdict"].startswith("skipped: --no-gate")
    assert rep["applied_clusters"] >= 1, rep["applied_clusters"]
    assert rep["applied_merges"] == len(rep["variant_to_canonical"]) >= 1
    assert rep["alias_provenance"]["origin"] == "sweep"


def test_the_backfilled_aliases_exclude_the_permanent_noise_shapes(tmp_path):
    """`--rebuild-aliases` removes the exhaust the 09-03 migration carried in, and
    leaves every routing row that actually works. Both halves are asserted because
    the first version of the prune failed only the second one: filtering alias
    surfaces by `looks_like_junk_entity` measured 263 deletions on the live store,
    including `.openclaw → OpenClaw` and `Autonomy task #24 → Autonomy Task #24` —
    real rows, whose removal would have lowered the very coverage ratio #475 exists
    to raise. The boundary that survived is `_is_exhaust_surface`: a code filename
    or a call fragment, and nothing that merely looks unusual.

    Seeded, not merely observed. The first version of this test inspected only the
    rows the apply had just written, and could not fail: `_tree` holds
    `vLLM/vllm/Intel/Intel Pipeline` (none exhaust-shaped) and `build_plan` filters
    junk out upstream at :332, so the apply set was clean by construction. The rows
    that matter are the ones already in the store when a run starts — 3,919 of them
    came from the JSON table, and `--rebuild-aliases` is the only path that touches
    them.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    exhaust = ("server.py", "kg_store.py", "query()")     # this pipeline's own debris
    working = (".openclaw",                               # dotted, but a real name
               "Neo et al. (Interpreting Vision Grounding in VLMs)")
    st = KGStore(db)
    try:
        for s in exhaust + working:          # inherited migration rows
            st.aliases.set(s, "vLLM", kind="semantic", origin="migration")
        assert all(st.aliases.resolve(s) == "vLLM" for s in exhaust + working), "seed did not land"
    finally:
        st.close()

    assert _run(root, db, out, "--apply", "--rebuild-aliases").returncode == 0

    st = KGStore(db)
    try:
        rows = list(st.aliases.rows())
    finally:
        st.close()
    surfaces = {r["surface"] for r in rows}
    assert [r["surface"] for r in rows if r["origin"] == "sweep"], "the apply wrote no rows to check"
    assert not (surfaces & set(exhaust)), f"--rebuild-aliases kept {sorted(surfaces & set(exhaust))}"
    assert set(working) <= surfaces, f"the prune ate working routing rows: {set(working) - surfaces}"
    assert not [s for s in surfaces if ers._is_exhaust_surface(s)], sorted(surfaces)


def test_a_clean_apply_does_not_report_itself_as_bypassed(tmp_path):
    """The other half: `safety` must not read as bypassed when nothing was.

    Seeded with a baseline on disk (2 active edges, the store's own count) so this
    actually exercises the name it carries. Without the file the run is not clean,
    it is unmeasured — #1557 — and `test_a_store_with_edges_and_no_baseline_file_
    still_applies_and_says_unmeasured` is the test for that case."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    (out / "graph-baseline.json").write_text(json.dumps({"active_edges": 2}))
    assert _run(root, db, out, "--apply").returncode == 0
    safety = _applied_report(out)["safety"]
    assert safety["allow_degraded"] is False
    assert safety["degraded_graph"] == "not degraded"
    assert safety["baseline_measured"] is True
    assert safety["active_edges"] == 2


def test_a_kill_between_the_transaction_and_the_report_leaves_no_dangling_pointer(tmp_path, monkeypatch):
    """A run can die anywhere. If it dies after the store transaction but before
    the report is written, every alias row it committed names a report that was
    never created — and the disposition audit's only word for that is
    `report_missing`, on a merge that genuinely happened. `claim_report` puts the
    file down first; this simulates the kill at that exact seam.

    In-process on purpose: the point is the ORDER inside main(), which a
    subprocess run cannot interrupt mid-way. `report_path` is still what the rows
    carry, so the assertion reads the store, not the log.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # in-process main(): #2968 refuses an apply with no floor
    real_dump = json.dump

    def dying_dump(obj, fh, *a, **kw):        # dies writing the FINAL report, nothing earlier
        if "entity-merges-applied" in getattr(fh, "name", ""):
            raise OSError("simulated kill after the store transaction")
        return real_dump(obj, fh, *a, **kw)

    # `--tiers` spelled out: #4197 refuses an --apply that omits it, and this node's
    # subject is the ORDER after the guard, not the guard. CASE,PUNCT is what the
    # fixture's SAFE clusters are (`--no-gate` keeps every suffix cluster in review).
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                     "--out-dir", str(out), "--no-gate", "--apply",
                                     "--tiers", "CASE,PUNCT"])
    monkeypatch.setattr(json, "dump", dying_dump)
    with pytest.raises(OSError):
        ers.main()
    monkeypatch.setattr(json, "dump", real_dump)

    st = KGStore(db)
    try:
        rows = [r for r in st.aliases.rows() if r["origin"] == "sweep"]
    finally:
        st.close()
    assert rows, "the apply wrote no rows, so the seam was never exercised"
    for r in rows:
        assert r["report_path"], f"{r['surface']!r} committed with no provenance at all"
        p = Path(r["report_path"])
        assert p.is_file(), f"alias provenance points at nothing: {p}"
        claimed = json.loads(p.read_text())
        assert claimed["report_status"] == "started", "a killed run must not claim completion"
        assert claimed["applied_clusters"] is None, "a killed run must not claim a count"


def test_the_gate_cache_path_is_plumbed_to_the_gate(tmp_path, monkeypatch):
    """The gate reads a cache under `_pipeline/memory-graph` by default. A test, or
    a dry-run on someone's laptop, that consults it is reading verdicts the real
    pipeline earned — and a verdict cache written by a run nobody authorized is
    worse: it feeds future applies. `--gate-cache` exists so a run can be hermetic;
    this pins the flag actually reaching the constructor."""
    seen = {}

    class GateSpy:
        def __init__(self, root, cache_path=None):
            seen["root"], seen["cache_path"] = root, cache_path

        def verdict(self, a, b):
            return {"decision": "REVIEW", "judges": {}}

    fake = types.ModuleType("entity_semantic_gate")
    fake.SemanticGate = GateSpy
    monkeypatch.setitem(sys.modules, "entity_semantic_gate", fake)
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # in-process main(): #2968 refuses an apply with no floor
    cache = tmp_path / "hermetic-verdicts.jsonl"
    # `--tiers` spelled out, for a reason specific to this node: it passes no
    # `--no-gate`, so the gate really is constructed here, and the #4197 refusal returns
    # BEFORE that construction — an omitted `--tiers` would leave the assertion below
    # reading an empty `seen` and pass as a plumbing bug rather than as a refusal.
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                     "--out-dir", str(out), "--apply", "--tiers", "CASE,PUNCT",
                                     "--gate-cache", str(cache)])
    assert ers.main() == 0
    assert seen["cache_path"] == cache, "the flag did not reach the gate"


def test_the_default_gate_cache_is_left_alone_when_a_run_names_its_own(tmp_path, monkeypatch):
    """The other direction: unset must stay the pipeline's own cache, or the flag
    silently breaks the nightly run it was added to protect."""
    seen = {}

    class GateSpy:
        def __init__(self, root, cache_path=None):
            seen["cache_path"] = cache_path

        def verdict(self, a, b):
            return {"decision": "REVIEW", "judges": {}}

    fake = types.ModuleType("entity_semantic_gate")
    fake.SemanticGate = GateSpy
    monkeypatch.setitem(sys.modules, "entity_semantic_gate", fake)
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # in-process main(): #2968 refuses an apply with no floor
    # `--tiers CASE,PUNCT` spelled out. Without it the #4197 refusal returns before the
    # gate is built, `seen` stays empty, and `seen["cache_path"] is None` below would
    # pass for the wrong reason — the assertion is about which cache_path the
    # CONSTRUCTED gate was handed, which requires construction to have happened.
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                     "--out-dir", str(out), "--apply", "--tiers", "CASE,PUNCT"])
    assert ers.main() == 0
    assert seen["cache_path"] is None        # the gate's own default, untouched


def test_an_apply_with_the_gate_on_reports_itself_as_not_bypassed(tmp_path):
    """`_run` hardcodes --no-gate, so every other end-to-end test here can only
    ever produce `no_gate: true`. The state the 09-03 apply needed to be caught in
    — a real run, gate up, saying so — has to be produced by the CLI too, or the
    report's most important field is only ever exercised in its bypassed form.
    --tiers excludes the suffix tier, so the gate is constructed and consulted
    nowhere: no judge is asked, no HTTP. `--gate-cache` keeps even the read off the
    production verdict cache — a run that reads verdicts the live pipeline earned
    is not measuring the gate, it is replaying it."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # in-process main(): #2968 refuses an apply with no floor
    r = subprocess.run([sys.executable, str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                        "--out-dir", str(out), "--apply", "--tiers", "PUNCT,CASE",
                        "--gate-cache", str(tmp_path / "hermetic-verdicts.jsonl")],
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    safety = _applied_report(out)["safety"]
    assert safety["no_gate"] is False, safety
    assert safety["gate_verdict"].startswith("ran"), safety
    assert safety["allow_degraded"] is False


def test_safety_record_names_the_gate_verdict_whichever_way_the_gate_ran():
    """`gate_verdict` is the one line a reviewer reads to know whether the suffix
    tier was judged at all, so each way the gate can go has to read differently."""
    g = ers.safety_record(True, False, None, {}, None)
    assert g["no_gate"] is True and g["gate_verdict"].startswith("skipped: --no-gate")
    g = ers.safety_record(False, False, None, {}, None)
    assert g["gate_verdict"].startswith("unavailable")
    assert g["degraded_graph"] == "not degraded" and g["allow_degraded"] is False
    g = ers.safety_record(False, False, object(),
                          {"gate_stats": {"asked": 4, "same": 2, "review": 2}}, None)
    assert g["gate_verdict"] == "ran: 4 suffix pairs judged, 2 SAME, 2 to review"
    g = ers.safety_record(False, True, object(), {}, "graph is degraded")
    assert g["allow_degraded"] is True
    assert g["degraded_graph"] == "bypassed: --allow-degraded"


# ── the 06f0e41 guard, pinned against the apply path itself ──────────────────

def test_the_name_shape_guard_still_refuses_the_09_03_shape():
    """06f0e41 removed the 0-degree shortcut: `X`, `X Loop` and `X Pipeline`
    share a normalization, but only the gate may say they are one system. This is
    the exact condition that fused 151 entities — every variant at degree 0."""
    assert ers.cluster_tier(["Voice-Loop", "Voice Pipeline", "voice"]) == "AMBIGUOUS"
    assert (ers.normalize_full("Voice-Loop") == ers.normalize_full("Voice Pipeline")
            == ers.normalize_full("voice") == "voice")
    # `X Loop` is not even shape-safe: the ambiguous suffix keeps it out of SAFE.
    assert ers.cluster_tier(["Voice-Loop", "voice"]) == "AMBIGUOUS"
    # `X` inside `X Pipeline` IS shape-safe, and still refuses without a gate —
    # this is the shortcut that fused 151 entities, at their exact 0-degree shape.
    ok, why = ers.decide_merge("SUFFIX_SAFE", "Voice Pipeline", ["Voice Pipeline", "voice"],
                              {"Voice Pipeline": 0, "voice": 0})
    assert ok is False and "gate" in why, why


def test_an_apply_leaves_voice_loop_voice_pipeline_and_voice_separate(tmp_path):
    """#475 clause 4: the backfill must not fuse them. Run through the real
    apply, not just the classifier, because the guard's whole point is what ends
    up in the alias table."""
    root = tmp_path / "facts"; root.mkdir()
    for name in sorted(VOICE):
        d = root / name; d.mkdir()
        fm = {"type": "facts", "entity": name, "category": "state",
              "facts": [{"entity": name, "fact": f"{name} exists.", "confidence": 0.9,
                         "category": "state"}]}
        (d / f"{name}-state.md").write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - state\n")
    db, out = tmp_path / "kg.sqlite", tmp_path / "out"; out.mkdir()
    existing = {d.name for d in root.iterdir() if d.is_dir()}
    st = KGStore(db)
    try:
        for name in sorted(VOICE):
            st.entities.register(name)
        # No edges: on 2026-09-03 every entity looked disconnected, which is the
        # condition the old 0-degree shortcut merged under. And a gate that says
        # SAME to everything: without it `gate=None` alone would keep every
        # suffix cluster out of the plan and the test would pass no matter how
        # badly the name-shape guard were broken.
        class Permissive:
            def verdict(self, a, b):
                return {"decision": "SAME", "judges": {}}

        assert ers.build_plan([], {"Voice Pipeline", "voice"}, gate=Permissive())["safe_clusters"] == 1, \
            "a permissive gate must be able to fuse `X` with `X Pipeline`, or this test proves nothing"
        plan = ers.build_plan([], existing, gate=Permissive())
        merged = {mm["variant"] for c in plan["safe_merges"] for mm in c.get("merges", [])}
        assert not (merged & VOICE), f"the plan would fuse {merged & VOICE}"
        ers.apply_merges(plan, st, root, rebuild_aliases=True, existing_dirs=existing,
                         entities=plan.get("all_entities", []),
                         report_path=str(out / "applied.json"))
        rows = [r for r in st.aliases.rows() if r["surface"] in VOICE]
        assert rows == [], f"the backfill wrote an alias for {rows}"
        # Every reader goes through `entity_naming.normalize`, which is
        # `store().resolve(name) or name`. All three must come back unchanged.
        # `resolve` returns the name itself or None; `normalize(name) == name` is
        # the claim every reader actually depends on, and it is what fails if any
        # surface of one of these becomes an alias for another. The `rows == []`
        # assertion above is what proves nothing mapped them at all.
        from app import entity_naming, kg_store
        kg_store.configure(db)
        try:
            for name in sorted(VOICE):
                assert st.resolve(name) in (None, name)
                assert entity_naming.normalize(name) == name
        finally:
            kg_store.reset()
    finally:
        st.close()


# ── symbols are meaning, not punctuation ─────────────────────────────────────

def test_symbol_bearing_names_are_never_a_mechanical_merge():
    """The first automatic CASE/PUNCT apply (2026-09-16) merged `C` and `C#`
    into `C++`, `pass^k` into `pass@k`, `τ²-bench` into `Bench` and
    `BrowseComp+` into `BrowseComp`. A name whose symbols differ is a
    different name; it goes to hand review, never through the semantic gate."""
    for a, b in [("C", "C++"), ("C#", "C++"), ("C# SDK", "C++ SDK"), ("pass^k", "pass@k"),
                 ("τ²-bench", "Bench"), ("BrowseComp+", "BrowseComp"), ("Office Q&A", "Office QA")]:
        tier, why = ers.classify_pair(a, b)
        assert tier == "SUFFIX_AMBIGUOUS" and "symbols" in why, (a, b, tier)
    # Separators still merge mechanically.
    for a, b in [("SWE-Bench", "SweBench"), ("Pierluca D'Oro", "Pierluca Doro"),
                 ("Amodio et al. (2007)", "Amodio et al. 2007"), ("Brando...", "Brando"),
                 ("Context forking", "Context Forking")]:
        assert ers.classify_pair(a, b)[0] in ("PUNCT", "CASE"), (a, b)
    assert ers.symbol_residue("C++") == "++" and ers.symbol_residue("τ²-bench") == "²τ"
    assert ers.symbol_residue("Amodio et al. (2007)") == ""


def test_build_plan_keeps_c_cpp_and_csharp_apart():
    dirs = {"C", "C++", "C#", "pass^k", "pass@k", "Context forking", "Context Forking"}
    plan = ers.build_plan(_edges([("C++", "Alan"), ("pass@k", "Alan")]), dirs, gate=None)
    safe_variants = {v for c in plan["safe_merges"] for v, _deg in c["variants"]}
    assert not ({"C", "C#", "C++", "pass^k", "pass@k"} & safe_variants), plan["safe_merges"]
    assert {"Context forking", "Context Forking"} <= safe_variants
    reviewed = {c["canonical"]: {v for v, _deg in c["variants"]} for c in plan["ambiguous"]}
    assert reviewed["C++"] == {"C", "C++", "C#"} and reviewed["pass@k"] == {"pass^k", "pass@k"}
    assert all(c["tier"] == "SUFFIX_AMBIGUOUS" for c in plan["ambiguous"])


# ── the fact-move half is resumable (#1558) ──────────────────────────────────
#
# The apply has two halves and a killable gap between them: aliases and every
# edge rewrite commit in one store transaction, and the fact files move AFTER it,
# because the filesystem cannot join that transaction. What makes the gap
# survivable is a journal — each variant's dir outcome written into the claimed
# apply report as it completes — plus `--resume <that report>` to finish what the
# kill left pending. These tests kill a run inside the window in-process, because
# a subprocess cannot be interrupted at a chosen line, and then finish it with the
# real CLI flag.

def _pair_facts(entity: str, texts: list[str]) -> str:
    fm = {"type": "facts", "entity": entity, "category": "state",
          "facts": [{"entity": entity, "fact": t, "confidence": 0.9, "category": "state"}
                    for t in texts]}
    return f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity} - state\n"


def _two_pair_tree(tmp_path):
    """Facts and a store holding TWO case pairs, each variant dir with TWO fact
    files: two variants so a kill can land *between* them, two files each so a
    kill can land *inside* one. The canonical of each pair carries two edges and
    the variant one, which is what makes degree — not a coin-flip — pick it.

    The fact files are indexed (`facts_idx.reindex`) because that is how a live
    tree arrives: the apply retags only a file its own index attributes to the
    variant, so in an unindexed fixture `retag_fact_file` is never reached and a
    kill patched onto it silently never fires.
    """
    root = tmp_path / "facts"
    db = tmp_path / "kg.sqlite"
    st = KGStore(db)
    for canonical, variant in (("vLLM", "vllm"), ("Gemma", "gemma")):
        (root / canonical).mkdir(parents=True)
        (root / canonical / f"{canonical}-state.md").write_text(
            _pair_facts(canonical, [f"{canonical} serves 40 req/s."]))
        (root / variant).mkdir(parents=True)
        (root / variant / f"{variant}-state.md").write_text(
            _pair_facts(variant, [f"{variant} restarts nightly at 04:00."]))
        (root / variant / f"{variant}-goal.md").write_text(
            _pair_facts(variant, [f"{variant} aims to halve cold start."]))
        st.entities.register(canonical); st.entities.register(variant)
        st.edges.add({"source": canonical, "target": "Ray", "type": "mentions"}, origin="test")
        st.edges.add({"source": canonical, "target": "Triton", "type": "mentions"}, origin="test")
        st.edges.add({"source": variant, "target": "Triton", "type": "mentions"}, origin="test")
    st.facts_idx.reindex([p for p in root.rglob("*.md")], root=root)
    st.close()
    return root, db


def _killed_apply(tmp_path, monkeypatch, die_after_retags: int):
    """Run `apply_merges` until it dies `die_after_retags` fact FILES into the
    move half — 2 lands between the two variants, 1 lands inside the first one.
    Returns (root, db, out_dir, claimed report path)."""
    root, db = _two_pair_tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    st = KGStore(db)
    dirs = {d.name for d in root.iterdir()}
    plan = ers.build_plan(st.edges.active(), dirs, allowed_tiers=["CASE"])
    assert len(plan["safe_merges"]) == 2, plan["safe_merges"]
    report = out / "entity-merges-applied-2026-09-26-20260926T000000Z.json"
    ers.claim_report(report, out / "entity-merges-latest.jsonl", "2026-09-26", "20260926T000000Z")
    real, seen = ers.retag_fact_file, [0]

    def dying(path, old, new):
        seen[0] += 1
        if seen[0] > die_after_retags:
            raise KeyboardInterrupt("killed in the fact-move window")
        return real(path, old, new)

    monkeypatch.setattr(ers, "retag_fact_file", dying)
    with pytest.raises(KeyboardInterrupt):
        ers.apply_merges(plan, st, root, rebuild_aliases=False, existing_dirs=dirs,
                         report_path=str(report))
    st.close()
    return root, db, out, report


def _fact_texts(root: Path) -> list[str]:
    """Every fact text on the tree, path by path — the census that catches a
    resume applying the same move twice."""
    return [f["fact"] for p in sorted(root.rglob("*.md"))
            for f in (yaml.safe_load(p.read_text().split("---")[1]) or {}).get("facts") or []]


def test_a_kill_in_the_move_window_journals_what_already_moved(tmp_path, monkeypatch):
    """Clause 1: a run interrupted after the store commit leaves a report that
    still PARSES, still says `started` and claims no count, and already lists
    every `dir_operations` entry it finished — so a later reader, and `--resume`,
    can tell the moved dirs from the untouched ones. Before #1558 `dir_ops` lived
    only in memory and reached disk in the final report a killed run never
    writes, so the stub said nothing about a merge that had half happened."""
    root, db, out, report = _killed_apply(tmp_path, monkeypatch, die_after_retags=2)
    doc = json.loads(report.read_text())              # an unparseable stub fails the test here
    assert doc["report_status"] == "started", "a killed run must not claim completion"
    assert doc["applied_clusters"] is None, "a killed run must not claim a count"
    done = [op for op in doc["dir_operations"] if op.get("done")]
    assert len(done) == 1, f"exactly one variant had finished: {doc['dir_operations']}"
    assert not (root / done[0]["variant"]).exists(), "the journal claims a dir still on disk"
    left = set(doc["variant_to_canonical"]) - {op["variant"] for op in done}
    assert len(left) == 1 and (root / left.pop()).exists(), \
        "the unfinished variant is still on disk and must not be in the journal"
    assert doc["edge_rewrites"], "the store half committed, so its ids belong in the journal"


def test_resume_finishes_only_the_dirs_the_kill_left_pending(tmp_path, monkeypatch):
    """Clause 2: `--resume <apply report>` replays only the `dir_operations` not
    yet recorded as done. This kills INSIDE the first variant — after one of its
    two files had moved, so nothing was journaled — and the resume must complete
    both variants: no file left under either variant dir, and every fact counted
    exactly once under its canonical (a re-applied move would show up as a
    duplicate text or a `_dup` sidecar)."""
    root, db, out, report = _killed_apply(tmp_path, monkeypatch, die_after_retags=1)
    stub = json.loads(report.read_text())
    assert [op for op in stub["dir_operations"] if op.get("done")] == [], \
        "the kill landed inside the first variant, so nothing may be journaled done"

    r = _run(root, db, out, "--resume", str(report))
    assert r.returncode == 0, r.stdout + r.stderr
    done = json.loads(report.read_text())
    assert done["report_status"] == "complete"
    assert {op["variant"] for op in done["dir_operations"] if op.get("done")} \
        == set(done["variant_to_canonical"]), done["dir_operations"]
    for variant in done["variant_to_canonical"]:
        vdir = root / variant
        assert not vdir.exists() or not list(vdir.rglob("*")), f"{variant} still holds files"
    assert not list(root.rglob("*_dup*")), "the resume wrote a sidecar instead of merging"
    assert sorted(_fact_texts(root)) == sorted([
        "vLLM serves 40 req/s.", "vllm restarts nightly at 04:00.",
        "vllm aims to halve cold start.", "Gemma serves 40 req/s.",
        "gemma restarts nightly at 04:00.", "gemma aims to halve cold start.",
    ]), "each moved fact must be counted exactly once under the canonical"


# ── a fact file whose OWN text carries a fence (#2138) ───────────────────────
#
# Two shapes, both produced by the fact writers themselves and both present in the
# live corpus (`Zero-width assertion regex bug/…-skill.md` reads 4 facts anchored /
# 2 naive, `False Absence Guard Pattern/…-state.md` 6 / 4):
#
#   * `yaml.dump` renders a multi-line fact as a single-quoted scalar whose
#     continuation lines are INDENTED, so a fact quoting a fence line keeps it —
#     indented, the only place YAML allows one inside a value;
#   * a fact quoting `` `---segment:` `` mid-sentence keeps the fence inline.
#
# Both sit after the opening `---`, so `text.split("---", 2)` cut the block in
# half there. What made that a data-loss bug rather than a parse error is that the
# truncated slice LOADS: it answers `{type, entity, category, facts}` with the
# half-cut fact still in the list and `source_doc`/`last_updated` gone. Every
# guard on this module's write path is an `if not fm`, so none of them fired, and
# the writer re-dumped the truncated dict over the file — 4 facts in, 2 out.

FENCE_ENTITY = "Fence Fusion Guard"
FENCE_SRC = "knowledge/software/fact-file-fence-handling.md"
FENCE_FACTS = [
    ("stat-001", 1, "The extractor anchors its insert on the opening fence line only.", 1.0),
    ("stat-002", 2, "Anchored with `$`, the insert lands inside `---segment:` and swallows the next key.", 0.9),
    ("stat-003", 3, "A re-dump reproduces the hazard line:\n---\nand a cut at the first fence loses the tail.", 0.9),
    ("stat-004", 4, "The anchored closing fence is the only rule that survives a re-dump.", 0.8),
]


def _fenced_fm(entity: str = FENCE_ENTITY, category: str = "state",
               facts: list | None = None) -> dict:
    """Front matter for a fact file whose facts carry a fence in their own text."""
    return {
        "type": "facts", "entity": entity, "category": category,
        "facts": [{"id": fid, "entity": entity, "fact": text, "confidence": conf,
                   "category": category, "provenance": "EXTRACTED",
                   "created_at": f"2026-09-23T05:18:39.0620{n:02d}+00:00",
                   "source_doc": FENCE_SRC}
                  for fid, n, text, conf in (facts or FENCE_FACTS)],
        "source_doc": FENCE_SRC, "last_updated": "2026-09-30T05:29:51.000000",
    }


def _write_fence_file(dir_: Path, fm: dict, entity: str = FENCE_ENTITY,
                      category: str = "state") -> Path:
    """Write it the way the fact writers do: `yaml.dump` between two bare fences."""
    dir_.mkdir(parents=True, exist_ok=True)
    p = dir_ / f"{entity}-{category}.md"
    p.write_text(f"---\n{yaml.dump(fm, sort_keys=False, allow_unicode=True)}---\n\n"
                 f"# {entity} - {category}\n", encoding="utf-8")
    return p


def test_parse_frontmatter_finds_every_fact_the_store_reader_finds(tmp_path):   # clause 1
    p = _write_fence_file(tmp_path / FENCE_ENTITY, _fenced_fm())
    text = p.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert any(ln.strip() == "---" and ln.startswith(" ") for ln in lines), \
        "fixture drift: no fact's own fence line survives inside its scalar any more"
    assert any("---" in ln and not ln.strip().startswith("---")
               for ln in lines), "fixture drift: no fact carries a fence inside its own prose"
    # The naive rule this replaces, recorded as the witness of what the file defeats:
    # the truncated slice PARSES, returning 2 of the 4 facts, the second one cut
    # mid-sentence, and no `source_doc`. `if not fm` cannot see that file.
    naive = yaml.safe_load(text.split("---", 2)[1]) or {}
    naive_texts = [f["fact"] for f in naive.get("facts") or []]
    assert len(naive_texts) == 2, f"fixture drift: the naive read no longer truncates: {naive_texts}"
    assert naive_texts[0] == FENCE_FACTS[0][2], naive_texts[0]
    assert FENCE_FACTS[1][2].startswith(naive_texts[1]), naive_texts[1]
    assert "source_doc" not in naive, naive

    fm, body = ers._parse_frontmatter(text)
    assert fm["facts"] == parse_fact_file(p)[1], \
        "the sweep's reader and the store's reader must name the same facts for one file"
    assert [f["id"] for f in fm["facts"]] == ["stat-001", "stat-002", "stat-003", "stat-004"]
    assert fm["source_doc"] == FENCE_SRC, "the keys sitting after the inner fence must come back"
    assert fm["last_updated"] == "2026-09-30T05:29:51.000000"
    assert body.startswith(f"# {FENCE_ENTITY} - state"), repr(body)


def test_merging_into_a_fence_bearing_destination_loses_no_fact(tmp_path):      # clause 2
    dst = _write_fence_file(tmp_path / FENCE_ENTITY, _fenced_fm())
    before = [f["fact"] for f in parse_fact_file(dst)[1]]
    assert len(before) == 4, before
    variant = f"{FENCE_ENTITY} System"
    src = _write_fence_file(tmp_path / variant,
                            _fenced_fm(entity=variant, facts=[
                                ("stat-001", 1, "A variant file: the insert is anchored on the newline, not the fence.", 0.9),
                                ("stat-002", 2, "A re-dump keeps a quoted fence inside the scalar, indented.", 0.8)]),
                            entity=variant)

    ers._merge_fact_file_into(src, dst)

    after = [f["fact"] for f in parse_fact_file(dst)[1]]   # anchored reader, post-write
    assert [t for t in before if t not in after] == [], "a destination fact vanished in the re-dump"
    assert len(after) == 6, f"4 destination facts plus the source's 2, got {len(after)}: {after}"
    fm = parse_fact_file(dst)[0]
    assert fm["entity"] == FENCE_ENTITY and fm["category"] == "state", fm
    assert fm["source_doc"] == FENCE_SRC, \
        "the file-level provenance key survived only in a read that never saw it"
    assert all(f.get("created_at") and f.get("source_doc") for f in parse_fact_file(dst)[1])


def test_apply_refuses_to_write_or_unlink_an_unparseable_fact_file(tmp_path):   # clause 3
    """A front matter with no closing fence cannot be read, so the apply must not
    write it and must not move it. Both files on the merge path are unparseable
    here: the variant's, which the loop used to merge-and-unlink, and the
    canonical's, which it used to re-dump from a dict it never parsed."""
    root, db = _tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    src = root / "vllm" / "vllm-state.md"            # the name this loop maps onto the dest below
    dst = root / "vLLM" / "vLLM-state.md"
    src.write_text("---\ntype: facts\nentity: vllm\ncategory: state\nfacts:\n"
                   "- entity: vllm\n  fact: front matter that never closes, so no rule can read it\n",
                   encoding="utf-8")
    dst.write_text("---\ntype: facts\nentity: vLLM\ncategory: state\nfacts: [\n", encoding="utf-8")
    src_bytes, dst_bytes = src.read_bytes(), dst.read_bytes()

    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert src.exists(), "the merge unlinked a source file this run had never read"
    assert src.read_bytes() == src_bytes, "an unreadable source was rewritten"
    assert dst.read_bytes() == dst_bytes, "an unreadable destination was re-dumped from nothing"
    assert str(src) in r.stdout and str(dst) in r.stdout, \
        f"the apply output must name each skipped path:\n{r.stdout}"

    rep = json.loads(next(out.glob("entity-merges-applied-*.json")).read_text())
    entry = [op for op in rep["dir_operations"] if op["variant"] == "vllm"]
    assert len(entry) == 1, rep["dir_operations"]
    assert sorted(entry[0].get("skipped_unparseable") or []) == sorted([str(src), str(dst)]), \
        "the refusal has to survive into the apply report, not just the terminal"
    assert entry[0]["files_moved"] == 0


# ── #2255: every name and every payload stamp is the UTC instant ─────────────
#
# Four sites minted the artefact clocks off `dt.datetime.now()` — the box clock,
# `America/Los_Angeles` on this machine — with a literal `Z` glued onto the
# rendered name, and a fifth read the same box clock for the `--date` default. The
# 2026-10-05 apply shipped both clocks in ONE artefact set: the report was named
# `entity-merges-applied-2026-10-05-20261005T142239Z.json` (14:22:39 PDT) while
# the `ledger.timestamp` inside it read `2026-10-05T21:22:40.345443+00:00`, seven
# hours later, and `graph-baseline.json` recorded `2026-10-05T21:21:12.454844+00:00`.
# The date half was local too, so after 17:00 PDT a run names the UTC *yesterday*
# while the +00:00 ledger inside the file names the day that just passed — and
# `--resume`, the apply-report lookup by date and #1538's audit all key off that
# date half. Today's 14:00-PDT run lands on the same calendar day, which is why
# this stayed invisible for so long.

NAME_PARTS = re.compile(r"-(\d{4}-\d{2}-\d{2})-(\d{8}T\d{6}Z)\.jsonl?$")
STAMP_ONLY = re.compile(r"(\d{8}T\d{6}Z)")


def _parts(path: Path) -> tuple[str, dt.datetime]:
    """`(date half, stamp as a UTC instant)` of a plan/apply artefact name. The
    stamp is read as the instant it CLAIMS to be, which is exactly what every
    later reader does with it."""
    m = NAME_PARTS.search(path.name)
    assert m, f"{path.name} is not named <prefix>-<YYYY-MM-DD>-<YYYYMMDDTHHMMSSZ>.json[l]"
    return m.group(1), dt.datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(
        tzinfo=dt.timezone.utc)


def _stamp_of(name: str) -> dt.datetime:
    """The `%Y%m%dT%H%M%SZ` component of any other artefact name (a store backup),
    read as the UTC instant it claims."""
    m = STAMP_ONLY.search(name)
    assert m, f"{name} carries no %Y%m%dT%H%M%SZ component"
    return dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)


def _run_tz(root, db, out, tz: str, *extra, tiers="CASE,PUNCT"):
    """The CLI in a SUBPROCESS whose `TZ` is forced. Pinning it is the whole point:
    `TZ` is read at `datetime.now()` call time, so on a box whose clock is already
    UTC every one of the assertions below would hold with the bug still in place.

    `tiers` exists for the same reason as `_run`'s since #4197: all three callers pass
    `--apply`, and that argv now has to name its tiers or the run refuses before naming
    any artefact — which is exactly the thing these nodes are trying to observe."""
    if not (out / "graph-baseline.json").exists():
        _seed_floor(out, db)   # #2968: an apply with no floor refuses, and this
                              # node is naming artefacts under a forced zone
    cmd = [sys.executable, str(SWEEP), "--facts-dir", str(root), "--db", str(db),
           "--out-dir", str(out), "--no-gate", *extra]
    if tiers is not None:
        cmd += ["--tiers", tiers]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120,
                          env=dict(os.environ, TZ=tz))


def _zone_whose_date_is_not_utc() -> str:
    """A zone whose CALENDAR DAY differs from UTC's at this instant, so a name
    dated by the box clock cannot pass the date-half assertion at any hour of the
    day: `Pacific/Kiritimati` (UTC+14, no DST) is a day ahead from 10:00Z onward
    and `Etc/GMT+12` (UTC−12) is a day behind until 12:00Z, and those two ranges
    cover every hour. Each caller asserts the difference as a fixture precondition
    rather than trusting this."""
    return "Pacific/Kiritimati" if dt.datetime.now(dt.timezone.utc).hour >= 10 else "Etc/GMT+12"


def _plan_and_report(out: Path) -> tuple[Path, Path]:
    plan = next((p for p in out.glob("entity-merges-*.jsonl") if not p.is_symlink()), None)
    report = next(out.glob("entity-merges-applied-*.json"), None)
    assert plan and report, f"{out} holds {sorted(q.name for q in out.iterdir())}"
    return plan, report


def test_plan_and_apply_names_are_the_utc_instant_under_a_forced_local_zone(tmp_path):
    """Clause 1: run the sweep in a subprocess with TZ=America/Los_Angeles and both
    the plan file and the apply report must carry a `%Y%m%dT%H%M%SZ` name component
    that parses as a UTC instant within 120 seconds of `datetime.now(timezone.utc)`
    at run time. Before the fix that gap was exactly 7 h (25,200 s) on this box."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    before = dt.datetime.now(dt.timezone.utc)
    r = _run_tz(root, db, out, "America/Los_Angeles", "--apply")
    after = dt.datetime.now(dt.timezone.utc)
    assert r.returncode == 0, r.stdout + r.stderr

    window = dt.timedelta(seconds=120)
    for artefact in _plan_and_report(out):
        stamp = _parts(artefact)[1]
        assert before - window <= stamp <= after + window, (
            f"{artefact.name} claims {stamp.isoformat()}, outside the run window "
            f"{before.isoformat()} .. {after.isoformat()} "
            f"(off by {(stamp - before).total_seconds():+.0f} s)")

    # Positive control: in that zone the wall clock is hours BEHIND UTC, so a stamp
    # rendered off it decodes to an instant hours before this run. Without this the
    # 120-second window above could be satisfied by the bug itself.
    as_utc = dt.datetime.now(ZoneInfo("America/Los_Angeles")).replace(tzinfo=dt.timezone.utc)
    assert (as_utc - before).total_seconds() < -3600, (
        "America/Los_Angeles is no longer behind UTC, so this test can no longer "
        "tell the two clocks apart")


def test_the_date_half_of_an_artefact_name_is_the_utc_day(tmp_path):
    """Clause 2: with no `--date` passed, the date half of BOTH names must equal
    `datetime.now(timezone.utc).strftime('%Y-%m-%d')`, so the day a name claims and
    the +00:00 ledger timestamp inside the file it names can never name different
    days. Run twice: once in the box's own zone, and once in a zone whose calendar
    day is NOT the UTC day right now, which is the case the local today-default got
    wrong. Each leg samples the UTC day AROUND its own run and skips rather than
    fails if UTC midnight moved underneath it — that window is a couple of seconds
    a day, and a failure there would say nothing about the code."""

    def run_leg(tz: str, sub: str) -> tuple[str, str, str]:
        here = tmp_path / sub
        root, db = _tree(here); out = here / "out"; out.mkdir(parents=True)
        before = dt.datetime.now(dt.timezone.utc)
        r = _run_tz(root, db, out, tz, "--apply")
        after = dt.datetime.now(dt.timezone.utc)
        assert r.returncode == 0, r.stdout + r.stderr
        return before.strftime("%Y-%m-%d"), after.strftime("%Y-%m-%d"), str(out)

    shifted = _zone_whose_date_is_not_utc()
    for tz, sub in (("America/Los_Angeles", "la"), (shifted, "shift")):
        utc_day, utc_day_after, out = run_leg(tz, sub)
        if utc_day != utc_day_after:
            pytest.skip(f"UTC rolled from {utc_day} to {utc_day_after} during the run")
        if tz != "America/Los_Angeles" and \
                dt.datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%d") == utc_day:
            pytest.skip(f"{tz} shares the UTC day at this instant, so a name dated by "
                        f"the box clock would look correct here")
        plan, report = _plan_and_report(Path(out))
        for artefact in (plan, report):
            date_half, stamp = _parts(artefact)
            assert date_half == utc_day, (
                f"{artefact.name} (TZ={tz}) is dated {date_half}, not the UTC day {utc_day}")
            assert stamp.strftime("%Y-%m-%d") == date_half, (
                f"{artefact.name}: its own stamp lands on {stamp.strftime('%Y-%m-%d')} "
                f"but its date half says {date_half}")
        rep = json.loads(report.read_text())
        assert rep["ledger"]["timestamp"].startswith(utc_day) and \
            rep["ledger"]["timestamp"].endswith("+00:00"), (
            f"{report.name} is dated {utc_day}, its ledger says {rep['ledger']['timestamp']}")
        assert rep["date"] == utc_day, (
            f"the report field dates itself {rep['date']!r}, its own name says {utc_day}")


def test_one_stamp_per_run_names_the_backup_and_survives_into_the_report(tmp_path):
    """Clause 3: the store-backup filename and the report's own `timestamp` field
    carry the SAME `%Y%m%dT%H%M%SZ` value as the report's filename, so no second
    clock is left naming anything in the apply path. The `timestamp` the run claims
    before its store transaction has to be the one still in the file afterwards:
    the complete report used to drop both `date` and `timestamp`, leaving the only
    stamp in the name."""
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    r = _run_tz(root, db, out, "America/Los_Angeles", "--apply")
    assert r.returncode == 0, r.stdout + r.stderr

    _, report_path = _plan_and_report(out)
    date_half, stamp = _parts(report_path)
    stamp_text = stamp.strftime("%Y%m%dT%H%M%SZ")
    rep = json.loads(report_path.read_text())
    assert rep["report_status"] == "complete", rep["report_status"]
    assert rep["timestamp"] == stamp_text, (
        f"the report field carries {rep.get('timestamp')!r}, its own name carries {stamp_text}")
    assert rep["date"] == date_half, f"the report field says {rep.get('date')!r}, not {date_half}"
    assert Path(rep["store_backup"]).name == f"kg-sweep-{stamp_text}.sqlite", (
        f"the store backup is named {Path(rep['store_backup']).name}, not after the "
        f"report's own stamp")


def test_the_resume_store_backup_stamp_is_utc_too(tmp_path, monkeypatch):
    """Clause 3's other half: `--resume` minted its OWN naive stamp for the store
    backup it takes before finishing a killed apply, so the recovery path kept a
    second clock even once the fresh apply named itself in UTC. The backup of the
    resume run must be a UTC instant, and the report it completes must keep the
    claiming run's stamp — a resume finishes a run, it does not rename it."""
    root, db, out, report = _killed_apply(tmp_path, monkeypatch, die_after_retags=2)
    claimed = json.loads(report.read_text())["timestamp"]   # whatever stamp THIS fixture claimed
    before = dt.datetime.now(dt.timezone.utc)
    r = _run_tz(root, db, out, "America/Los_Angeles", "--resume", str(report))
    after = dt.datetime.now(dt.timezone.utc)
    assert r.returncode == 0, r.stdout + r.stderr

    backups = sorted((out / "store-backups").glob("kg-sweep-resume-*.sqlite"))
    assert backups, "the resume took no store backup"
    stamp = _stamp_of(backups[-1].name)
    window = dt.timedelta(seconds=120)
    assert before - window <= stamp <= after + window, (
        f"{backups[-1].name} claims {stamp.isoformat()}, outside the resume window "
        f"{before.isoformat()} .. {after.isoformat()}")
    done = json.loads(report.read_text())
    assert done["report_status"] == "complete", done["report_status"]
    assert done["timestamp"] == claimed, (
        f"the resume overwrote the claiming run's stamp {claimed!r} with {done['timestamp']!r}")


def naive_clock_calls(source: str) -> list[str]:
    """Every naive box-clock CALL in a module — `datetime.now()` with no timezone
    argument, `date.today()`, and the `datetime.utcnow()` spelling, which takes no
    argument precisely so that it cannot carry one. Read out of the AST, because the
    item's `git grep` proxy also fires on prose that merely names the old call, and a
    guard that fires on comments gets silenced."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        attr, base = node.func.attr, ast.unparse(node.func.value)
        if not (base.endswith("datetime") or base.endswith("date")):
            continue
        naive = (attr in ("today", "utcnow", "utcfromtimestamp")
                 or (attr == "now" and not node.args and not node.keywords))
        if naive:
            found.append(f"{base}.{attr}() at line {node.lineno}")
    return found


def test_no_naive_clock_call_is_left_in_the_script():
    """The verify command this item was filed with — `git grep -n
    "datetime.now().strftime\\|date.today()" -- scripts/memory/entity-resolution-sweep.py`
    → 0 hits — pinned as a test, with a positive control so a pattern that had
    drifted from the shape cannot report a clean script."""
    assert naive_clock_calls(SWEEP.read_text(encoding="utf-8")) == [], \
        f"naive box-clock calls left: {naive_clock_calls(SWEEP.read_text(encoding='utf-8'))}"
    control = naive_clock_calls(
        "import datetime as dt\nts = dt.datetime.now().strftime('%Y%m%dT%H%M%SZ')\n"
        "d = dt.date.today().isoformat()\nu = dt.datetime.utcnow().isoformat()\n"
        "ok = dt.datetime.now(dt.timezone.utc).isoformat()\n")
    assert len(control) == 3 and not any("now(dt.timezone" in c for c in control), (
        f"the pattern no longer separates the clocks it exists to catch: {control}")


def test_the_merged_fact_file_and_the_seen_ledger_stamp_in_utc(tmp_path):
    """The other two payload clocks this script ran on: `_merge_fact_file_into`
    wrote `last_updated` off the box clock into the VAULT fact file it merged into,
    and `_append_seen_proposals` wrote `evaluated_at` off it into the proposals
    seen-ledger — while `agent_mcp/facts.py:597` and the fact extractor both stamp
    `last_updated` in UTC. An aware value is distinguishable from a naive one on
    any box, so this needs no forced TZ: a naive local stamp has no offset to read."""
    src = tmp_path / "vllm-state.md"
    dst = tmp_path / "vLLM-state.md"
    for path, entity in ((src, "vllm"), (dst, "vLLM")):
        fm = {"type": "facts", "entity": entity, "category": "state",
              "facts": [{"entity": entity, "fact": f"{entity} serves 40 req/s.",
                         "confidence": 0.9, "category": "state"}]}
        path.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity} - state\n",
                        encoding="utf-8")
    before = dt.datetime.now(dt.timezone.utc)
    ers._merge_fact_file_into(src, dst)
    merged = yaml.safe_load(dst.read_text().split("---")[1])
    touched = dt.datetime.fromisoformat(merged["last_updated"])
    assert touched.tzinfo is not None and touched.utcoffset() == dt.timedelta(0), (
        f"last_updated {merged['last_updated']!r} carries no UTC offset, so every "
        f"later reader has to guess which clock it came from")
    assert abs((touched - before).total_seconds()) <= 120, merged["last_updated"]

    ledger = tmp_path / "seen-proposals.jsonl"
    assert ers._append_seen_proposals(ledger, [{"canonical": "vLLM", "variant": "vllm",
                                                "confidence": 0.9}]) == 1
    seen = json.loads(ledger.read_text().splitlines()[-1])
    evaluated = dt.datetime.fromisoformat(seen["evaluated_at"])
    assert evaluated.tzinfo is not None and evaluated.utcoffset() == dt.timedelta(0), (
        f"evaluated_at {seen['evaluated_at']!r} is naive; #2255's class rule is that "
        f"a naive stamp in a machine-facing payload is read as UTC by every later reader")
    assert abs((evaluated - before).total_seconds()) <= 120, seen["evaluated_at"]


def test_the_offset_bearing_stamp_still_reads_through_the_store_and_the_index(tmp_path):
    """The seam the new `last_updated` shape crosses: `rebuild_index.py:230-232` reads
    that key out of frontmatter and calls `isoformat()` on it only if it IS a datetime,
    and the store's own `parse_fact_file` is what the sweep itself and the nightly
    digester read fact files with. YAML quotes an ISO string carrying an offset, so the
    value arrives as the same `str` it always did and the only change a later reader
    can see is the `+00:00` suffix — the shape `agent_mcp/facts.py:687` has been
    writing into this very key on every MCP fact write."""
    src = tmp_path / "vllm-state.md"
    dst = tmp_path / "vLLM-state.md"
    texts = {"vllm": "vllm serves 40 req/s.", "vLLM": "vLLM was merged into on 2026-10-05."}
    for path, entity in ((src, "vllm"), (dst, "vLLM")):
        fm = {"type": "facts", "entity": entity, "category": "state",
              "facts": [{"entity": entity, "fact": texts[entity],
                         "confidence": 0.9, "category": "state"}]}
        path.write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {entity} - state\n",
                        encoding="utf-8")
    ers._merge_fact_file_into(src, dst)

    fm, facts = parse_fact_file(dst)
    assert len(facts) == 2, [f["fact"] for f in facts]
    assert isinstance(fm["last_updated"], str), (
        f"the store reader hands back a {type(fm['last_updated']).__name__} for "
        f"last_updated, not the str every consumer of that key already assumes")
    assert fm["last_updated"].endswith("+00:00"), fm["last_updated"]
    assert dt.datetime.fromisoformat(fm["last_updated"]).utcoffset() == dt.timedelta(0)

    index_view = fm["last_updated"]
    if hasattr(index_view, "isoformat"):        # rebuild_index.py:231's branch
        index_view = index_view.isoformat()
    assert index_view == fm["last_updated"], "the index would re-render the stamp differently"


# The apply report #2255's premise was measured out of has no git history of its own —
# the sweep never overwrites one, it mints a new name each run — so the bytes behind the
# quoted numbers are committed here and re-derived rather than quoted. Their durable home
# is the vault witness `backlog/data/<same name>`; a node cannot open THAT path because the
# gate runs with HOME at the round home, where `~/obsidian` does not exist, and a node that
# skipped on a missing vault would pin nothing.
WITNESS = Path(__file__).resolve().parent / "fixtures" / \
    "entity-merges-applied-2026-10-05-20261005T142239Z.json"


def test_the_witness_bytes_still_carry_the_gap_the_item_quotes():
    """Clause 4: every figure this item quotes comes out of the committed bytes, line
    count included — 151 lines, which is what `wc -l` of the witness answers — and the
    copy is the vault's byte for byte whenever the vault is reachable."""
    assert WITNESS.exists(), f"{WITNESS} is gone, and with it the item's witness"
    text = WITNESS.read_text(encoding="utf-8")
    # `wc -l` counts NEWLINES, and the report is written without a trailing one, so the
    # answer is 151 where `splitlines()` would say 152. Counting the way the clause's
    # command counts is the only way this assertion means the same thing twice.
    assert text.count("\n") == 151, (
        f"{WITNESS.name} carries {text.count(chr(10))} newlines; `wc -l` on the witness "
        f"answers 151")
    rep = json.loads(text)

    date_half, claimed = _parts(WITNESS)     # the claim the FILENAME makes
    assert date_half == "2026-10-05" and claimed.isoformat() == "2026-10-05T14:22:39+00:00", (
        f"the witness is no longer named for the 14:22:39 PDT instant the item quotes: "
        f"{WITNESS.name}")
    assert rep["ledger"]["timestamp"] == "2026-10-05T21:22:40.345443+00:00", rep["ledger"]
    gap = (dt.datetime.fromisoformat(rep["ledger"]["timestamp"]) - claimed).total_seconds()
    assert 7 * 3600 <= gap < 7 * 3600 + 120, (
        f"the name and its own ledger are {gap:.0f} s apart, not the 7 h 0 m 1 s "
        f"(25,201 s) that is America/Los_Angeles at UTC-7 plus the second between the two "
        f"readings — the defect this item is about")
    assert date_half == rep["ledger"]["timestamp"][:10], (
        "the two halves agree on the day, which is exactly the luck the item records: a "
        "14:22-PDT run is before the 17:00-PDT point where the local day and the UTC day "
        "part company")

    assert Path(rep["store_backup"]).name == "kg-sweep-20261005T142239Z.sqlite", (
        f"the store backup is named {Path(rep['store_backup']).name}; clause 3's second "
        f"naive clock is no longer visible in the witness")
    assert "timestamp" not in rep and "date" not in rep, (
        f"this report carries {rep.get('timestamp')!r}/{rep.get('date')!r}; a COMPLETE "
        f"apply report carried neither key before #2255, which is why clause 3's "
        f"'the report's own timestamp field' had to be restored, not just corrected")

    vault = Path.home() / "obsidian" / "backlog" / "data" / WITNESS.name
    if vault.exists():
        assert vault.read_bytes() == WITNESS.read_bytes(), (
            f"the committed copy and {vault} are no longer the same bytes")


# ── #4197 — an --apply that omits --tiers refuses ────────────────────────────
#
# `--tiers` used to default to `",".join(ALL_TIERS)` (`06f0e410`, 2026-09-03), so a
# bare `--apply` — the shape `skills/semantic-entity-resolution/SKILL.md:47` and `:196`
# still print — allowed every tier, SUFFIX_SAFE included, and the only thing standing
# between that argv and an unattended suffix merge was caller discipline in
# `skills/entity-resolution-sweep/SKILL.md:59`. Measured on the live store the day this
# shipped: today's bare dry-run plan held 25 rows at `tier: SUFFIX_SAFE,
# status: SAFE`, and the plan the 16:01Z nightly apply actually executed from held 0 —
# because it passed `--tiers CASE,PUNCT`. One of those 25 is `Hermes`(degree 68) ←
# `Hermes Agent`(degree 26), gate SAME, total 94, inside HIGH_VALUE_GATE = 150, so no
# other guard on the apply path would have refused it.
#
# The guard fires on the OMISSION, not on a tier: the default still resolves to
# ALL_TIERS for a dry run, because a plan that quietly classifies two tiers less than
# the reviewer has always seen is a false zero — the exact defect at
# `scripts/memory/kg_hygiene.py:547`.

#: The tier-restricted form the refusal has to name: the argv in every apply report's
#: ledger, and the one the nightly #48 job runs.
DAILY_APPLY_ARGV = "--apply --tiers CASE,PUNCT"


def _gate_that_agrees(monkeypatch, decisions=("SAME",)):
    """Install a fake `entity_semantic_gate` whose verdicts come back SAME.

    A SAME is what a gate-approved suffix cluster looks like to `build_plan`
    (:608), and it is the only route to a SUFFIX_SAFE row marked SAFE — under the
    `--no-gate` that the rest of this file passes, every suffix cluster is review,
    which is why the two nodes that need a SAFE suffix cluster cannot use `_run`.
    """
    calls = {"built": 0, "i": 0, "decisions": list(decisions)}

    class AgreeGate:
        def __init__(self, root, cache_path=None):
            calls["built"] += 1

        def verdict(self, a, b):
            d = calls["decisions"][calls["i"] % len(calls["decisions"])]
            calls["i"] += 1
            return {"decision": d, "judges": {"a": d, "b": d, "c": d}}

    fake = types.ModuleType("entity_semantic_gate")
    fake.SemanticGate = AgreeGate
    monkeypatch.setitem(sys.modules, "entity_semantic_gate", fake)
    return calls


def test_apply_without_tiers_refuses_and_names_the_restricted_form(tmp_path):
    """Clause 1: a bare `--apply` exits non-zero, says the restricted form, writes nothing.

    `--no-gate` is passed on purpose: the point is that the refusal is about the TIER
    SET, so nothing on the gate path may be what the run stops for. The out dir is real
    and writable, so an absent report is a refused write and not an absent dir.

    The literal gets three assertions because the first draft satisfied "in stdout" and
    still failed the clause's purpose: it printed `REFUSING --apply: --tiers was not
    given…` on line one and put the form two lines lower, so the only line carrying the
    word `--apply` was the refusal sentence, and anything reading the output line by
    line — a human in a terminal, a grep, or a reviewer — could assemble the repair as
    `--apply` here and `CASE,PUNCT` there. That is this module's own oldest defect, a
    phrase made invisible by a line break, and a repair command is the worst place to
    meet it. So the form has to be on the FIRST emitted line, and it has to be one
    contiguous string in the script's own text, where a reader who reaches for
    `git grep --apply` instead of the terminal is looking.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # so the refusal cannot be #2968's floor guard wearing this hat
    r = _run(root, db, out, "--apply", "--no-gate", tiers=None)
    assert r.returncode != 0, f"a bare --apply still runs:\n{r.stdout}"
    assert DAILY_APPLY_ARGV in r.stdout, (
        f"the refusal does not name the form to use instead ({DAILY_APPLY_ARGV!r}):\n"
        f"{r.stdout[-900:]}")
    first = r.stdout.lstrip().splitlines()[0]
    assert DAILY_APPLY_ARGV in first, (
        f"the form is not on the refusal's first emitted line, the line an operator "
        f"reads before doing anything else: {first!r}")
    src = SWEEP.read_text()
    assert DAILY_APPLY_ARGV in src, (
        f"{DAILY_APPLY_ARGV!r} is not one contiguous string in {SWEEP.name}, so a reader "
        "or a reviewer grepping the script for the form finds nothing even though the "
        "run prints it")
    assert list(out.glob("entity-merges-applied-*.json")) == [], (
        "an apply that refused still wrote an apply report, so a reviewer of the out "
        "dir cannot tell a refusal from a merge")
    st = KGStore(db)
    try:
        assert st.aliases.resolve("vllm") is None, (
            "the refusal left an alias behind: the store was written after the decision")
    finally:
        st.close()


def test_the_refusal_precedes_the_store_open_and_the_gate_build(tmp_path, monkeypatch, capsys):
    """Clause 2: the refusal is before EVERY effect, not just before the merge.

    `main()` reached `KGStore(Path(args.db))` nine lines after parsing and built the
    semantic gate nine lines after that, both long before `if not args.apply` — so a
    guard bolted beside the degraded-graph check would have opened the store, built a
    judge and written the plan JSONL on its way to refusing. Two independent witnesses
    say it does not: the `--db` path is under a parent directory that does not exist, so
    a store open surfaces here as a raised exception rather than as a refusal
    (`KGStore` creates the sqlite file, so checking only for the file would not tell an
    open from a create), and a fake gate module counts its own instantiations.

    It runs `ers.main()` in process rather than through `_run` because a
    monkeypatched `sys.modules` entry does not cross a subprocess boundary: a child
    would import the real `entity_semantic_gate`, the counter would stay at zero for a
    reason that has nothing to do with the guard, and the node would pass on a bug.
    """
    built = _gate_that_agrees(monkeypatch)
    root, db = _tree(tmp_path)
    db = tmp_path / "no-store-here" / "kg.sqlite"     # parent absent: an open would raise
    out = tmp_path / "out"; out.mkdir()
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                      "--out-dir", str(out), "--apply"])
    rc = ers.main()
    say = capsys.readouterr().out
    assert rc != 0, f"a bare --apply still returns {rc}"
    assert DAILY_APPLY_ARGV in say, say[-900:]
    assert built["built"] == 0, (
        "the semantic gate was constructed on a run that refused, so the guard sits "
        "after the gate build and an --apply that omits --tiers still starts a judge")
    assert not (tmp_path / "no-store-here").exists(), (
        "the refusal left the --db parent behind: the store was opened (or created) "
        "before refusing, which is the side effect this node exists to catch")
    assert list(out.glob("entity-merges-*")) == [], (
        "the refused run wrote plan or report artefacts into the out dir")


def _suffix_pair_tree(tmp_path):
    """`_tree` plus one gate-approvable suffix cluster: `Voice Pipeline` ← `voice`.

    Both names get a fact file in `_tree`'s own shape, and each gets two edges, because
    two degree guards sit between a SUFFIX_SAFE pair and a SAFE marking:
    `SUFFIX_DEGREE_GUARDS["suffix_min_degree"]` (2) refuses a cluster with any variant
    below it — a zero-degree ghost here would produce a review row and a node silently
    asserting nothing — and `HIGH_VALUE_GATE` (150) refuses one above it. Two plus two
    is 4, so neither guard is what approves this cluster; only the gate's SAME is.
    """
    root, db = _tree(tmp_path)
    for name in ("Voice Pipeline", "voice"):
        d = root / name; d.mkdir(parents=True)
        fm = {"type": "facts", "entity": name, "category": "state",
              "facts": [{"entity": name, "fact": f"{name} exists.", "confidence": 0.9,
                         "category": "state"}]}
        (d / f"{name}-state.md").write_text(f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# {name} - state\n")
    st = KGStore(db)
    for name in ("Voice Pipeline", "voice"):
        st.entities.register(name)
    for _ in range(2):
        st.edges.add({"source": "Voice Pipeline", "target": "Whisper", "type": "mentions"},
                     origin="test")
        st.edges.add({"source": "voice", "target": "Whisper", "type": "mentions"},
                     origin="test")
    st.close()
    return root, db


def _plan_rows(out: Path) -> list[dict]:
    """The rows of the run's plan JSONL, which is what kg_hygiene's reader counts."""
    plans = sorted(out.glob("entity-merges-*.jsonl"))
    assert plans, "the run wrote no plan file"
    return [json.loads(l) for l in plans[-1].read_text().splitlines() if l.strip()]


def test_the_bare_dry_run_still_classifies_a_suffix_cluster_as_safe(tmp_path, monkeypatch):
    """Clause 3: omitting `--tiers` on a dry run is still the all-tier plan.

    The false-zero this assertion defends is named in
    `scripts/memory/kg_hygiene.py:535-547`: a reviewer counts suffix clusters in the
    plan by reading its rows, so a default that quietly dropped SUFFIX_SAFE from a dry
    run reports an EMPTY QUEUE on a store holding one — and on the live store that day,
    25. The resolution therefore lives in `main()` and not in the argparse default:
    ALL_TIERS for the run that only looks, refusal for the run that writes.
    `kg_hygiene.py:547` is the read this keeps from going silently to zero.

    In process, with the fake agreeing gate, because `--no-gate` (which `_run` hardcodes)
    puts every suffix cluster in review by design and the tier flag would never be
    exercised.
    """
    _gate_that_agrees(monkeypatch)
    root, db = _suffix_pair_tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                      "--out-dir", str(out)])
    assert ers.main() == 0
    rows = _plan_rows(out)
    safe = [x for x in rows if x.get("status") == "SAFE" and x.get("tier") == "SUFFIX_SAFE"]
    assert safe, (
        "the bare dry-run plan holds no SAFE SUFFIX_SAFE row, so the queue a reviewer "
        "counts at kg_hygiene.py:547 is empty while the store has one waiting")
    voice = [x for x in safe if "voice" in json.dumps(x).lower()]
    assert len(voice) == 1, f"expected the voice pair among {safe}"
    assert "SUFFIX_JUDGED" in voice[0]["decision"], voice[0]["decision"]
    # Which of the two names is canonical is the sweep's own pick, not this node's claim.
    assert {voice[0]["canonical"], *("" if not voice[0].get("variants") else
            [v[0] for v in voice[0]["variants"]])} >= {"voice", "Voice Pipeline"}, voice[0]
    # The negative control, in the flag's own words: `build_plan` marks a cluster it
    # demoted with `tier <TIER> excluded by --tiers` (:628). No row may carry it, because
    # a bare dry run that resolved to fewer than three tiers would say so here in the
    # plan a reviewer reads — and only here: a dry run writes no report, so the plan's
    # rows are the whole record of what the run was permitted to consider.
    assert not [x for x in rows if "excluded by --tiers" in x.get("decision", "")], (
        "the bare dry run demoted a cluster the way an explicit `--tiers` does, so "
        "omitting the flag no longer means all three tiers")
    assert list(out.glob("entity-merges-applied-*.json")) == [], (
        "a dry run with no --tiers wrote an apply report")


def test_the_daily_apply_argv_still_merges_and_reports_its_two_tiers(tmp_path):
    """Clause 4: `--apply --tiers CASE,PUNCT` — the argv in every report's ledger — is untouched.

    This is the run that has to keep working, so it is asserted at the two ends of it:
    the store change and the alias rows (the merge happened), and `tiers_allowed`
    (what the reviewer of the report is told the run was permitted to do). `_run`
    spells exactly this argv by default now, so every apply fixture in this file is a
    second copy of the same claim; this node is the one that says so out loud.
    """
    root, db = _tree(tmp_path); out = tmp_path / "out"; out.mkdir()
    # `_run` appends `--tiers CASE,PUNCT` by default, so this is the nightly argv
    # assembled in one place; `rep["ledger"]["argv"]` below is the witness that the flag
    # really reached the process, which is why the node does not also spell it by hand.
    r = _run(root, db, out, "--apply")
    assert r.returncode == 0, f"the nightly argv no longer applies:\n{r.stdout}{r.stderr}"
    rep = _applied_report(out)
    assert rep["tiers_allowed"] == ["CASE", "PUNCT"], rep["tiers_allowed"]
    assert "CASE,PUNCT" in rep["ledger"]["argv"], rep["ledger"]["argv"]
    assert not (root / "vllm").exists() and (root / "Intel Pipeline").exists()
    st = KGStore(db)
    try:
        assert st.aliases.resolve("vllm") == "vLLM", "the CASE merge did not land"
    finally:
        st.close()


def test_explicit_suffix_tier_still_merges_the_gate_approved_cluster(tmp_path, monkeypatch):
    """Clause 5: the guard is on the OMISSION only — the named human route survives.

    Same fixture and same agreeing gate as clause 3, with `--tiers SUFFIX_SAFE` spelled
    out. If this run refuses, the guard has become a tier ban rather than an
    omission-check, and the one merge path that a gate-approved suffix cluster has —
    `skills/entity-resolution-sweep/SKILL.md:101`, the person-only apply of #4009 — is
    closed by a flag whose help text never says so.
    """
    _gate_that_agrees(monkeypatch)
    root, db = _suffix_pair_tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # the #2968 floor guard must not be what this run stops for
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                      "--out-dir", str(out), "--apply",
                                      "--tiers", "SUFFIX_SAFE"])
    rc = ers.main()
    assert rc == 0, (
        "--apply --tiers SUFFIX_SAFE was refused, so the guard fires on a tier rather "
        f"than on an omitted flag (rc={rc})")
    rep = _applied_report(out)
    assert rep["tiers_allowed"] == ["SUFFIX_SAFE"], rep["tiers_allowed"]
    assert rep["report_status"] == "complete", rep["report_status"]
    assert rep["applied_merges"] >= 1, rep["applied_merges"]
    assert "SUFFIX_SAFE" in " ".join(rep["ledger"]["argv"]), rep["ledger"]["argv"]
    assert (root / "vllm").exists(), (
        "a SUFFIX_SAFE-only apply merged the CASE cluster too, so the flag has stopped "
        "restricting anything")
    left = [n for n in ("voice", "Voice Pipeline") if (root / n).exists()]
    assert len(left) == 1, (
        f"the gate-approved pair survived as {left}; an apply naming its tier has to "
        "collapse it into one directory")
    gone = "voice" if left == ["Voice Pipeline"] else "Voice Pipeline"
    st = KGStore(db)
    try:
        assert st.aliases.resolve(gone) == left[0], rep
    finally:
        st.close()


# ── #4369: gate evidence must outlive the run that produced it ───────────────
#
# The 12 SUFFIX merges of `entity-merges-applied-2026-11-19-20261119T010911Z.json`
# were judged against `--gate-cache
# /tmp/claude-1000/-home-alansrobotlab-lloyd/bed9670b-…/scratchpad/suffix-hold-cache.jsonl`.
# `/tmp` is tmpfs on this box (`df -T /tmp`), so the store now holds 12 merges whose
# verdicts exist nowhere durable: one reboot and the record of WHY each was allowed is
# gone, with nothing in the tree to say which merges had evidence and which did not.
# One of the 12 (`Feature Enablement System` -> `FeatureEnablement`) had no row in the
# pairs store at all, so for that pair the tmpfs file was the whole of the evidence.
# Two fixes, both here: the apply refuses a cache outside the durable store, and the
# verdict row itself carries the date it was made.

#: Where gate evidence has to live. Read from the gate module rather than spelled out,
#: so this file cannot drift from the store the sweep actually checks against.
DURABLE = Path(esg.DURABLE_DIR)


def test_a_suffix_apply_judged_outside_the_durable_store_applies_nothing(tmp_path):
    """Clause 5, first half: the CLI refuses, exits non-zero, and touches nothing.

    Run as a subprocess through `_run`, because the refusal has to hold against the REAL
    gate module: the in-process nodes in this file replace `entity_semantic_gate` in
    `sys.modules` with a stub that has no `DURABLE_DIR`, and a guard tested only against
    that stub would pass by being unable to find its own store.

    `--no-gate` is what `_run` passes, and it stays: the guard is about WHERE the verdict
    evidence lives, so nothing on the gate path may be the reason the run stops. The out
    dir is real and writable, so an absent report is a refused write rather than an
    absent directory — the same shape #4197's refusal node is held to.
    """
    root, db = _suffix_pair_tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)   # the #2968 floor guard must not be what this run stops for
    cache = tmp_path / "scratchpad" / "suffix-hold-cache.jsonl"
    r = _run(root, db, out, "--apply", "--tiers", "SUFFIX_SAFE",
             "--gate-cache", str(cache), tiers=None)

    assert r.returncode != 0, (
        f"a SUFFIX apply judged against {cache} still ran (rc={r.returncode}):\n"
        f"{r.stdout[-900:]}")
    assert "outside the durable verdict store" in r.stdout, r.stdout[-900:]
    assert str(DURABLE) in r.stdout, (
        "the refusal does not name the directory the cache has to be inside, so the "
        f"operator cannot repair it: {r.stdout[-900:]}")
    assert not list(out.glob("entity-merges-applied-*.json")), (
        "the run wrote an apply report, so a SUFFIX apply is on the record even though "
        "this guard refused it")
    for name in ("voice", "Voice Pipeline"):
        assert (root / name).is_dir(), f"{name} was moved by a run that refused"
    st = KGStore(db)
    try:
        assert st.aliases.resolve("voice") is None, "a refused apply wrote an alias"
    finally:
        st.close()


def test_a_suffix_apply_judged_inside_the_durable_store_still_runs(tmp_path, monkeypatch):
    """The other half of the same clause: the durable spelling is not a tier ban.

    `--gate-cache` inside the store, everything else exactly the human apply of #4009.
    If this run refuses, the guard has become a ban on the only apply route a
    gate-approved suffix cluster has, and the person following `SKILL.md:101` is told to
    do the thing the tool now refuses.
    """
    _gate_that_agrees(monkeypatch)
    root, db = _suffix_pair_tree(tmp_path)
    out = tmp_path / "out"; out.mkdir()
    _seed_floor(out, db)
    cache = DURABLE / "test-durable-verdicts.jsonl"
    monkeypatch.setattr(sys, "argv", [str(SWEEP), "--facts-dir", str(root), "--db", str(db),
                                      "--out-dir", str(out), "--apply",
                                      "--tiers", "SUFFIX_SAFE", "--gate-cache", str(cache)])
    rc = ers.main()

    assert rc == 0, (
        f"--apply --tiers SUFFIX_SAFE with a cache inside {DURABLE} was refused "
        f"(rc={rc}); the guard is a location check, not a ban on the tier")
    assert _applied_report(out)["report_status"] == "complete"


def test_the_durability_guard_joins_the_default_store_by_resolution(tmp_path):
    """The guard's OWN store, with no `durable_dir` passed: resolution, not string match.

    Every arm calls the guard without `durable_dir`, so the directory being joined is
    the real `entity_semantic_gate.DURABLE_DIR` — the one the CLI uses when an operator
    names no cache at all — and the arms are the cases a `startswith` check gets wrong:
    * the gate's own default file and a path under a subdirectory of the store, both
      legitimate, and refusing them would stop the nightly and any tidy operator;
    * a sibling whose NAME carries the store's prefix (`memory-graph-archive`), which is
      exactly as ephemeral as `/tmp` and must be refused;
    * a link standing OUTSIDE the store whose target is inside it. Resolution follows
      the link to the store, and the guard accepts: the rule is where the BYTES live,
      and there the verdicts survive a reboot.

    The mirror arm — a link inside the store pointing at a tmpfs file, which resolution
    must refuse — is `test_the_guard_accepts_only_a_cache_resolved_inside_the_store`,
    which builds its store under `tmp_path`. This node writes nothing into the real
    store and never creates a path inside it: gate SM_20261119_195639 caught this node
    failing on its second run (`FileExistsError` from `link.symlink_to`, the first run's
    `points-elsewhere.jsonl` still standing in the store), which is what a test that
    writes into the directory its own guard protects does — it pollutes the store it is
    meant to defend and then trips over its own residue.
    """
    inside = DURABLE / "semantic-verdicts.jsonl"
    assert ers.gate_cache_durability_refusal(inside, {"SUFFIX_SAFE"}) is None
    assert ers.gate_cache_durability_refusal(DURABLE / "gates" / "x.jsonl",
                                             {"SUFFIX_SAFE"}) is None
    assert ers.gate_cache_durability_refusal(DURABLE, {"SUFFIX_SAFE"}) is None

    refused = ers.gate_cache_durability_refusal(
        DURABLE.parent / (DURABLE.name + "-archive") / "v.jsonl", {"SUFFIX_SAFE"})
    assert refused and "outside the durable verdict store" in refused, (
        f"a directory named like the store but not the store was accepted: {refused!r}")

    from_outside = tmp_path / "convenient-link.jsonl"
    from_outside.symlink_to(inside)
    assert ers.gate_cache_durability_refusal(from_outside, {"SUFFIX_SAFE"}) is None, (
        "a link whose target is the durable store was refused, so the guard is "
        "comparing names rather than asking where the verdicts are written")


def test_the_guard_accepts_only_a_cache_resolved_inside_the_store(tmp_path):
    """What counts as "inside", with the store pinned to a directory under tmp_path.

    The arms are the cases a naive prefix test gets wrong, and the store is passed in so
    the node never writes into the real one:
    * the gate's own default file, a subdirectory of the store, and the directory itself
      — all legitimate, and refusing them would stop the nightly and any tidy operator;
    * a sibling whose NAME shares the store's prefix (`memory-graph-archive`) — a
      startswith test waves it through, and it is exactly as ephemeral as /tmp;
    * a symlink standing inside the store that points at a file outside it — resolution
      follows the link, because the question is where the BYTES live, not where the name
      is. The same resolution is what makes a `/tmp` symlinked into the store fail rather
      than pass.
    """
    store = tmp_path / "_pipeline" / "memory-graph"
    store.mkdir(parents=True)
    outside = tmp_path / "scratchpad"
    outside.mkdir()

    assert ers.gate_cache_durability_refusal(store / "semantic-verdicts.jsonl",
                                             {"SUFFIX_SAFE"},
                                             durable_dir=store) is None
    assert ers.gate_cache_durability_refusal(store / "gates" / "x.jsonl",
                                             {"SUFFIX_SAFE"},
                                             durable_dir=store) is None, \
        "a cache in a subdirectory of the store was refused, though its verdicts survive"
    assert ers.gate_cache_durability_refusal(store, {"SUFFIX_SAFE"},
                                             durable_dir=store) is None

    sibling = store.parent / "memory-graph-archive"
    sibling.mkdir()
    refused = ers.gate_cache_durability_refusal(sibling / "v.jsonl", {"SUFFIX_SAFE"},
                                                durable_dir=store)
    assert refused and "outside the durable verdict store" in refused, (
        f"a directory named like the store but not the store was accepted: {refused!r}")

    real = outside / "on-tmpfs.jsonl"
    real.write_text("{}\n", encoding="utf-8")
    link = store / "points-elsewhere.jsonl"
    link.symlink_to(real)
    linked = ers.gate_cache_durability_refusal(link, {"SUFFIX_SAFE"}, durable_dir=store)
    assert linked and "outside the durable verdict store" in linked, (
        "a symlink inside the store pointing outside it was accepted, which makes the "
        "directory a formality rather than a guarantee")


def test_the_durability_guard_only_bites_where_suffix_can_be_applied(tmp_path):
    """Silent where the tier cannot be applied, so the nightly is not stopped.

    #48 runs `--apply --tiers CASE,PUNCT` on schedule and may legitimately name a scratch
    cache; SUFFIX_SAFE is in `ALL_TIERS`, so the default tier set CAN reach a suffix
    apply and is guarded. An unset `--gate-cache` is the gate's own default file, inside
    the store, and is the nightly's shape — it must never be refused.
    """
    outside = tmp_path / "scratch" / "v.jsonl"
    assert ers.gate_cache_durability_refusal(outside, {"CASE", "PUNCT"}) is None
    guarded = ers.gate_cache_durability_refusal(outside, set(ers.ALL_TIERS))
    assert guarded and "SUFFIX_SAFE" in guarded, (
        "the default tier set, which includes SUFFIX_SAFE, was waved through")
    assert ers.gate_cache_durability_refusal(None, set(ers.ALL_TIERS)) is None, (
        "an unset --gate-cache, which is the gate's own durable default, was refused")


def test_a_gate_verdict_written_to_the_durable_cache_carries_its_judgement_date(tmp_path):
    """Clause 5, second half: the verdict row is dated, like the pairs store's rows.

    `grep -c '"judged_at"' lloyd-data/_pipeline/memory-graph/semantic-verdicts.jsonl`
    returns 0 over 311,627 bytes, while every row of `semantic-verdicts-pairs.jsonl`
    carries one. With no date on a verdict, "first approved 2026-09-24" can only be
    reconstructed from plan FILENAMES, which is why an apply could not be placed in time
    and why #4196 could close on "the apply has never run".

    The cached re-run is the half that matters: the row is written once and returned
    again by key, so its `judged_at` is the date of the FIRST judgement of this
    (a, b, definitions) triple and a re-run must not quietly renew it.
    """
    facts = tmp_path / "facts"
    for name, definition in (("Morning Briefing", "An automated daily digest task."),
                             ("Morning Briefing System",
                              "A proactive system that surfaces staleness in the "
                              "daily digest.")):
        d = facts / name
        d.mkdir(parents=True)
        fm = {"type": "overview", "entity": name, "category": "overview",
              "definition": definition}
        (d / f"{name}-overview.md").write_text(
            f"---\n{yaml.dump(fm, sort_keys=False)}---\n\n# Summary\n\n{definition}\n",
            encoding="utf-8")
    cache = tmp_path / "memory-graph" / "semantic-verdicts.jsonl"
    cache.parent.mkdir()

    def _gate():
        return esg.SemanticGate(facts, cache, judge_fns={
            "a": lambda p: "SAME — the same digest", "b": lambda p: "SAME — yes"})

    verdict = _gate().verdict("Morning Briefing System", "Morning Briefing")
    assert verdict["decision"] == "SAME", verdict["judges"]

    rows = [json.loads(l) for l in cache.read_text(encoding="utf-8").splitlines() if l]
    assert len(rows) == 1, rows
    assert "judged_at" in rows[0], (
        "a gate verdict is undatable, so an apply judged from it cannot be placed in "
        "time — the defect #4369 exists for")
    stamp = dt.datetime.fromisoformat(rows[0]["judged_at"])
    assert stamp.tzinfo is not None, "a naive stamp is read as UTC by every later reader"

    again = _gate().verdict("Morning Briefing System", "Morning Briefing")
    assert again["cached"] is True and again["judged_at"] == rows[0]["judged_at"], again
    rows2 = [json.loads(l) for l in cache.read_text(encoding="utf-8").splitlines() if l]
    assert len(rows2) == 1, "the cached pair was re-judged and re-dated"


# ── #4998: a human HOLD stops the merge, not just the report ──────────────────

def test_a_tier_apply_leaves_a_held_pair_unmerged_and_names_it(tmp_path):
    """Clause 4: `--apply --tiers SUFFIX_SAFE` with no per-pair flag cannot merge a pair
    Alan ruled HOLD, and the apply report says which pairs it refused.

    The CLI exposes `--apply`, `--tiers`, `--gate-cache` and `--resume` and nothing that
    selects a pair, and it will not get one: #4228 already recorded that a tier apply
    takes the whole tier, so the only place a per-pair ruling can bind is the code that
    consumes `safe_merges`. On the 2026-12-08 plan set that is the difference between a
    ruling and a rumour - the durable copy the 2026-11-09 split told the operator to keep
    (`memory-graph/suffix-hold-cache.jsonl`) is not on disk, the verdict cache still
    answers SAME as the latest row for all ten held pairs, and so a bare tier apply that
    day would have merged 11 clusters, 10 of them against a written human ruling.

    Both edges are crossed here on purpose: `build_plan` with the DEFAULT rulings (the
    shipped record, no argument passed) must put the ruling on the cluster, and
    `apply_merges` must act on it. The assertion that matters is on the store - no alias
    row for the held variant - because that absence is the whole of what "not merged"
    means, and the report field beside it is what tells a person it happened.
    """
    st = KGStore(tmp_path / "kg.sqlite")
    dirs = {"Reviewer", "Reviewer Agent", "Morning Briefing", "Morning Briefing System"}
    gate = FakeGate({("Reviewer Agent", "Reviewer"): "SAME",
                     ("Morning Briefing System", "Morning Briefing"): "SAME"})
    plan = ers.build_plan(_edges([("Reviewer", "Alan"), ("Morning Briefing", "Alan")]),
                          dirs, gate=gate, allowed_tiers={"SUFFIX_SAFE"})

    safe = {c["canonical"]: c for c in plan["safe_merges"]}
    assert sorted(safe) == ["Morning Briefing", "Reviewer"], sorted(safe)
    assert safe["Reviewer"]["human_ruling"]["verdict"] == "HOLD", safe["Reviewer"]
    assert safe["Reviewer"]["human_ruling"]["ruled_on"] == "2026-11-09"
    assert "human_ruling" not in safe["Morning Briefing"], safe["Morning Briefing"]

    report = ers.apply_merges(plan, st, tmp_path / "facts", rebuild_aliases=False,
                              existing_dirs=dirs)

    assert st.aliases.resolve("Reviewer Agent") is None, \
        "a held pair must not be reachable through an alias after a tier apply"
    assert st.aliases.resolve("Reviewer") is None, \
        "the held canonical is not merged into anything either"
    assert report["variant_to_canonical"] == {"Morning Briefing System": "Morning Briefing"}, \
        report["variant_to_canonical"]
    assert st.aliases.resolve("Morning Briefing System") == "Morning Briefing"
    held = report["held_by_ruling"]
    assert [h["canonical"] for h in held] == ["Reviewer"], held
    assert held[0]["ruled_on"] == "2026-11-09" and held[0]["ruled_by"] == "Alan", held
    st.close()


def test_a_held_cluster_stays_counted_and_out_of_the_store(tmp_path):
    """The ruling annotates the cluster rather than deleting it, and the tier arithmetic
    still adds up.

    Removing a held cluster from `safe_merges` inside `build_plan` would have moved it to
    `ambiguous` and changed its status, so the hygiene row's `approved + refused ==
    tier total` would stop adding up and the queue would look two clusters smaller for a
    reason no report explains. It is also the difference between a plan that says "the
    gate approved this and a person held it" and a plan that looks like the gate never
    passed it - the reading that made #4998's predecessor conclude the queue had no
    owner. The two clusters here are SAFE at tier SUFFIX_SAFE with the ruling attached;
    and an apply of that plan moves nothing, which is the empty-but-not-silent case the
    `held_by_ruling` field exists to distinguish from "nothing to do".
    """
    st = KGStore(tmp_path / "kg.sqlite")
    dirs = {"Reviewer", "Reviewer Agent", "Planner", "Planner Agent"}
    gate = FakeGate({("Reviewer Agent", "Reviewer"): "SAME",
                     ("Planner Agent", "Planner"): "SAME"})
    plan = ers.build_plan(_edges([("Reviewer", "Alan"), ("Planner", "Alan")]),
                          dirs, gate=gate, allowed_tiers={"SUFFIX_SAFE"})
    assert plan["safe_clusters"] == 2, plan["safe_clusters"]
    # `status` is written by `write_plan_jsonl` at serialise time, so in memory the
    # cluster is SAFE by membership of `safe_merges` plus its tier and the gate's word.
    assert all(c["tier"] == "SUFFIX_SAFE" for c in plan["safe_merges"]), plan["safe_merges"]
    assert all(c["decision"].startswith("SUFFIX_JUDGED") for c in plan["safe_merges"])
    assert all(c["human_ruling"]["verdict"] == "HOLD" for c in plan["safe_merges"])

    report = ers.apply_merges(plan, st, tmp_path / "facts", rebuild_aliases=False,
                              existing_dirs=dirs)
    assert report["variant_to_canonical"] == {}, report["variant_to_canonical"]
    assert report["alias_writes"] == 0
    assert report["rewritten_edges"] == 0
    assert sorted(h["canonical"] for h in report["held_by_ruling"]) == \
        ["Planner", "Reviewer"], report["held_by_ruling"]
    st.close()


def test_the_delegation_ruling_refuses_the_subagent_pair_on_the_seed_alone(tmp_path):
    """#5258 clause 3: the 2026-12-16 HOLD on `Subagent` <- `subagent system` binds the
    apply through the seed alone — no argument passed, no overlay on disk.

    The rail itself is #4998's and is unchanged here; what is new is WHOSE word travels
    it. Every row the two tests above pin is Alan's, and the pair this one pins was ruled
    under his 2026-10-05 standing delegation, so the question a reader can legitimately
    ask — does the apply obey a ruling no person wrote, or does a ruling bind only because
    the caller happened to pass it in? — went unanswered by any test until now.
    `apply_merges` is called with `hold_rulings` left at its default, which is the shape
    of a nightly run and of any future SUFFIX apply: the only source of the verdict is
    `scripts/memory/suffix-rulings.json` in the tree.

    The assertion that matters is on the store. `held_by_ruling` is the report's
    explanation; the absent alias row is the refusal.
    """
    st = KGStore(tmp_path / "kg.sqlite")
    dirs = {"Subagent", "subagent system"}
    gate = FakeGate({("subagent system", "Subagent"): "SAME"})
    plan = ers.build_plan(_edges([("Subagent", "Alan")]), dirs, gate=gate,
                          allowed_tiers={"SUFFIX_SAFE"})

    safe = {c["canonical"]: c for c in plan["safe_merges"]}
    assert "Subagent" in safe, sorted(safe)
    ruling = safe["Subagent"]["human_ruling"]
    assert ruling["verdict"] == "HOLD", ruling
    assert ruling["ruled_on"] == "2026-12-16", ruling
    assert ruling["ruled_by"].startswith("Lloyd"), ruling

    report = ers.apply_merges(plan, st, tmp_path / "facts", rebuild_aliases=False,
                              existing_dirs=dirs)

    assert report["variant_to_canonical"] == {}, report["variant_to_canonical"]
    assert report["alias_writes"] == 0, report
    assert st.aliases.resolve("subagent system") is None, \
        "a pair the delegation held must not be reachable through an alias"
    assert st.aliases.resolve("Subagent") is None, "the canonical is not merged either"
    held = report["held_by_ruling"]
    assert [h["canonical"] for h in held] == ["Subagent"], held
    assert held[0]["ruled_on"] == "2026-12-16" and held[0]["ruled_by"].startswith("Lloyd"), \
        held
    st.close()
