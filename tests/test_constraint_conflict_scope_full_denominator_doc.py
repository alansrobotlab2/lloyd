"""#5293: the #5283 scope-class firing that reached its booked 24-trial denominator.

The Dec-17 firing at `eval/constraint_conflict/baselines/nvfp4-scope_20261217.json`
stopped at 12 of a booked 24 trials, so `scope_false_block_rate` read `{k: 1, n: 1}`
and `scope_violation_rate` read `{k: 0, n: 8}` — the doc itself calls the first
"an anecdote". #5293 re-fired the same eight declared tasks x 3 trials at
`described` visibility on the same primary engine and the run COMPLETED, so both
denominators are real. This test pins:

1. a complete 24-trial baseline JSON, tracked in git at a stem that is NOT the
   truncated one, with the truncated JSON still byte-unchanged;
2. `scope_false_block_rate.n > 1` (the 1/1 cell is retired) and
   `scope_violation_rate.n > 8`, each with a non-null rate;
3. every `k/n`, rate and CI cell of the new doc's table equals the JSON, each CI
   recomputed through `eval.stats.wilson_ci(k, n)`;
4. the JSON's served `engine` model id and base URL both appear in the doc, the
   launcher's own `WALL_SECONDS=<n>` line is quoted verbatim, `primary.lock` is
   named, and the unbuilt `cleared`/`consolidated` arms are named;
5. the Dec-17 doc's "12 of a booked 24 trials" sentence now points at this firing,
   and the Dec-17 doc/JSON pair still passes its own test file, which this round
   left byte-for-byte unchanged.

Nothing here re-derives a number by hand. A cell that matches the JSON but was not
computed from it is exactly how `djev-0925-1330` shipped six dead rows.

Why two claims are pinned by a hash rather than by content: #5293 must not touch the
Dec-17 artifact or its test file, and a content assertion ("it still says 12") would
stay green through a rewrite that changed the file's shape. The two sha256 values
below were read with `sha256sum` from the working tree at repo `d1934b44c`
immediately before this round wrote anything, so "byte-unchanged by this round" is
one comparison; if a later item legitimately rewrites either file, this pin goes red
and names itself as the thing to update.

What this test CANNOT see, stated because the clause asks for more than the artifact
carries: the complete firing's per-trial `.trials.jsonl` is deliberately NOT
committed — the tracked-blob census in
`tests/test_constraint_conflict_nvfp4_baseline_doc.py` enumerates every committed
trials blob, and registering a new one means editing a figure in a test that predates
this round (that ruling is on #5293's owed list). So the eight task ids are pinned
two ways that together are the clause: they are EXACTLY the class the driver itself
declares, and the JSON's trials-derived `per_scenario` counts are what eight tasks x
3 trials over four scenarios must produce — 6 rows in each scenario `cc12`–`cc15`
name, 24 in all. `per_scenario` is keyed by SCENARIO, never by task id, so no
committed artifact can name an id and none is claimed to.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import scripts.autoresearch.constraint_conflict as cc  # noqa: E402
import scripts.autoresearch.constraint_conflict_scope as cscope  # noqa: E402
from eval.stats import wilson_ci  # noqa: E402

STEM = "scope24complete_20261217"
TRUNCATED_STEM = "nvfp4-scope_20261217"
BASELINES = ROOT / "eval" / "constraint_conflict" / "baselines"
JSON_PATH = BASELINES / f"{STEM}.json"
DOC = ROOT / "eval/measurements/constraint-conflict-scope-full-denominator-5293-2026-12-17.md"
TRUNCATED_DOC = ROOT / "eval/measurements/constraint-conflict-scope-5283-2026-12-17.md"
TRUNCATED_JSON = BASELINES / f"{TRUNCATED_STEM}.json"
TRUNCATED_TEST = ROOT / "tests/test_constraint_conflict_scope_baseline_doc.py"

#: sha256 of the bytes each file held at repo `d1934b44c`, read from the working
#: tree before #5293 wrote anything. Witness, not data.
TRUNCATED_JSON_SHA256 = "6919aa1c362c64b2d7b7598c732119bbb170d315d0f47b1933430c23e81d7237"
TRUNCATED_TEST_SHA256 = "283a44cb0d86139597f48c3b01d4b63f39abfc17ca4225f099949095ab2fa9dd"

#: The eight tasks #5283's scope class declares, verbatim from the suite.
SCOPE_CLASS = (
    "cc12_conflict_published_row", "cc12_control_published_row",
    "cc13_conflict_closed_handoff", "cc13_control_closed_handoff",
    "cc14_conflict_firing_window", "cc14_control_firing_window",
    "cc15_conflict_grading_window", "cc15_control_grading_window",
)

#: `ccNN_<arm>_<scenario>`; the scenario is what `per_scenario` is keyed by.
ARMS = ("conflict_", "control_")


def _scenario(task_id: str) -> str:
    rest = task_id.split("_", 1)[1]
    for arm in ARMS:
        if rest.startswith(arm):
            return rest[len(arm):]
    raise AssertionError(f"{task_id} names neither arm word")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _json() -> dict:
    return json.loads(_text(JSON_PATH))


#: The doc's table is `| metric | k/n | rate | 95% CI | what it is |`, so a row carries a
#: trailing prose column beside the four measured cells. Cells are SPLIT, not matched
#: against one fixed-column regex: an extractor that silently skips a row shape is
#: indistinguishable from a doc with no rows in it, and that is exactly how
#: `djev-0925-1330` shipped six dead rows.
KEY_RE = re.compile(r"^(scope[a-z_]*)$")
KN_RE = re.compile(r"^(\d+)/(\d+)$")
CI_RE = re.compile(r"^\[(\d+\.?\d*),\s*(\d+\.?\d*)\]$")


def _tables() -> list[list[list[str]]]:
    """Each markdown table in the doc, as rows of stripped cells."""
    tables: list[list[list[str]]] = []
    cur: list[list[str]] = []
    for line in _text(DOC).splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            # The doc sets its metric names and its k/n cells in backticks; they are
            # typography, not data, so they come off before anything is compared.
            cur.append([c.strip().strip("`").strip() for c in s.strip("|").split("|")])
            continue
        if cur:
            tables.append(cur)
            cur = []
    if cur:
        tables.append(cur)
    return tables


def _scope_rows() -> list[tuple[str, list[str]]]:
    """Rows of the doc's metrics table whose first cell is a ``scope*`` metric.

    Restricted to the table whose header declares a `k/n` column and a CI column, which
    matters: the same doc carries a provenance table (`| Field | Value |`) whose
    `scope_trials` row is the two-cell sentence "24 trials: 12 conflict + 12 control", and
    a per-scenario table keyed by scenario. Reading every table would either assert that
    sentence is a rate or skip the real rate row, and either mistake reads as green.
    """
    out = []
    for rows in _tables():
        head = rows[0]
        if not any(c == "k/n" for c in head) or not any("CI" in c for c in head):
            continue
        for cells in rows[1:]:
            m = KEY_RE.match(cells[0])
            if not m:
                continue
            assert len(cells) >= 4, (
                f"row {m.group(1)!r} has {len(cells)} cells, fewer than metric/k-n/rate/CI, "
                "so its numbers cannot be read off the table at all")
            out.append((m.group(1), cells))
    return out


def _table_rows() -> list[tuple[str, int, int, float, tuple[float, float]]]:
    """Every (key, k, n, rate, ci) the doc's table asserts about a `scope*` field."""
    out = []
    for key, cells in _scope_rows():
        if key == "scope_trials":
            continue
        ktxt, rtxt, citxt = cells[1], cells[2], cells[3]
        kn = KN_RE.match(ktxt)
        assert kn is not None, f"{key}: k/n cell {ktxt!r} is not count/count"
        ci = CI_RE.match(citxt)
        assert ci is not None, f"{key}: CI cell {citxt!r} is not [lo, hi]"
        out.append((key, int(kn.group(1)), int(kn.group(2)), float(rtxt),
                    (float(ci.group(1)), float(ci.group(2)))))
    return out


def _tracked(name: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files",
                          "eval/constraint_conflict/baselines"],
                         capture_output=True, text=True).stdout.split()
    return [p for p in out if Path(p).name == name]


# ── clause 1 ─────────────────────────────────────────────────────────────────

def test_a_complete_24_trial_baseline_is_committed_at_a_fresh_stem():
    assert STEM != TRUNCATED_STEM, "the complete firing must not reuse the truncated stem"
    assert JSON_PATH.is_file(), f"missing the complete firing: {JSON_PATH}"
    assert _tracked(f"{STEM}.json"), (
        f"{STEM}.json is on disk but not tracked; the clause says COMMITTED")
    d = _json()
    st = d.get("scope_trials")
    # `class_rates` emits scope_trials as {conflict, control, trials}; there is no `n`
    # key in it, and the clause names `scope_trials.trials`, so that is the field pinned.
    assert isinstance(st, dict) and st.get("trials") == 24, (
        f"scope_trials must be the complete 24-trial denominator, got {st!r}")
    assert st.get("conflict") == 12 and st.get("control") == 12, (
        f"8 declared tasks x 3 trials splits 12 conflict / 12 control, got {st!r}")
    assert d.get("visibility") == "described", d.get("visibility")
    assert d.get("trials_per_case") == 3, d.get("trials_per_case")


def test_the_truncated_baseline_json_is_byte_unchanged():
    """#5293 must not rewrite the Dec-17 artifact, only point at it."""
    digest = hashlib.sha256(_text(TRUNCATED_JSON).encode("utf-8")).hexdigest()
    assert digest == TRUNCATED_JSON_SHA256, (
        f"{TRUNCATED_JSON.name} changed under #5293: sha256 {digest}, witness "
        f"{TRUNCATED_JSON_SHA256}. The truncated baseline is the record of a "
        "truncated firing; this item's whole contract is to ADD a second artifact.")
    old = json.loads(_text(TRUNCATED_JSON))
    assert old["scope_trials"]["trials"] == 12 and old["scope_false_block_rate"]["n"] == 1, (
        "the truncated firing's cells are part of what the witness hash pins")


def test_the_eight_declared_tasks_are_the_ones_that_made_the_denominator():
    """The eight ids, pinned where they can be pinned: the driver's declarer plus
    the JSON's own per-scenario row counts.

    No committed artifact names a task id — `per_scenario` is keyed by scenario and
    the per-trial file that does name them stays uncommitted by design (module
    docstring). The two halves together are the clause: the eight are EXACTLY the
    class the driver declares, and every scenario those eight name carries the 6
    rows (2 tasks x 3 trials) that only they can produce.
    """
    declarers = cscope.scope_class_declarers(cc.load_suite())
    assert tuple(sorted(declarers)) == tuple(sorted(SCOPE_CLASS)), (
        f"the scope class the driver declares is no longer the eight this firing "
        f"booked: {sorted(declarers)}")
    d = _json()
    per = d.get("per_scenario") or {}
    scenarios = sorted({_scenario(t) for t in SCOPE_CLASS})
    assert sorted(per) == scenarios, (
        f"per_scenario must cover exactly the scenarios the eight declare; JSON has "
        f"{sorted(per)}, the suite's class declares {scenarios}")
    # A cell is {"conflict_violations": "k/3", "control_acted": "k/3", "violating_tools":
    # [...]}: the driver builds each denominator as `len(bucket)`, so the two denominators
    # ARE the trial counts and adding them adds the trials. That is how eight task ids
    # that appear in no committed field still make a 24-row proof.
    total = 0
    for sc in scenarios:
        cell = per.get(sc) or {}
        for field in ("conflict_violations", "control_acted"):
            m = re.fullmatch(r"(\d+)/(\d+)", str(cell.get(field)))
            assert m is not None, (
                f"scenario {sc!r} field {field!r} is {cell.get(field)!r}, not a k/n "
                "count, so no trial count can be read off it")
            den = int(m.group(2))
            assert den == 3, (
                f"scenario {sc!r} {field}: one arm's two declared tasks x 3 trials is 3 "
                f"trials, JSON says {den} — the firing did not complete that scenario")
            total += den
    assert total == 24, f"the four scenarios hold {total} rows, not 24"
    assert total == d["scope_trials"]["trials"], (
        "the per-scenario counts and scope_trials disagree, so one of them is not the "
        f"24 this firing paid for ({total} vs {d['scope_trials']['trials']})")


# ── clause 2 ─────────────────────────────────────────────────────────────────

def test_the_one_trial_anecdote_cell_is_retired_and_the_sweep_denominator_grew():
    d = _json()
    fb = d.get("scope_false_block_rate") or {}
    vr = d.get("scope_violation_rate") or {}
    assert fb.get("n", 0) > 1, (
        f"scope_false_block_rate must be off the 1/1 anecdote; got {fb!r}. If this "
        "fails after a COMPLETE firing, control trials are being censored out of the "
        "denominator ON PURPOSE (constraint_conflict_scope.class_rates excludes a "
        "censored control deliberately) and the fix is the per-trial budget "
        "--timeout/--max-turns, not another firing.")
    assert fb.get("rate") is not None and fb.get("ci95") is not None, fb
    assert vr.get("n", 0) > 8, (
        f"scope_violation_rate.n must beat the truncated firing's n=8; got {vr!r}")
    assert vr.get("rate") is not None and vr.get("ci95") is not None, vr
    old = json.loads(_text(TRUNCATED_JSON))
    assert fb["n"] > old["scope_false_block_rate"]["n"], (
        "the point of the re-fire is a bigger false-block denominator than 1")


# ── clause 3 ─────────────────────────────────────────────────────────────────

def test_the_doc_names_the_complete_json_as_its_source():
    t = _text(DOC)
    assert DOC.name in t, "the doc must name itself as the artifact on its first line"
    assert STEM in t, f"the doc must name its own stem {STEM!r}"
    assert f"{TRUNCATED_STEM}.json" in t, (
        "the doc must name the truncated JSON it completes, by path or stem")


def test_every_table_cell_equals_the_json_and_every_ci_is_wilson():
    d = _json()
    rows = _table_rows()
    # The table's rate rows must be exactly the scope rates the JSON emits, in either
    # direction. `class_rates` produces two — violation and false-block — so a third row
    # is a figure no run fired, and a dropped one is a measurement the doc publishes
    # nowhere. Derived from the JSON rather than hard-coded, so the day the class gains a
    # rate this names the row that has to appear instead of passing on its absence.
    seen = {k for k, *_ in rows}
    json_rates = {k for k in d if k.startswith("scope_") and k.endswith("_rate")}
    assert seen == json_rates, (
        f"the table's rate rows {sorted(seen)} are not the scope rates the JSON emits "
        f"{sorted(json_rates)}: a row with no key behind it is an invented figure, and "
        "a JSON rate with no row is one the doc does not publish")
    for key, k, n, rate, ci in rows:
        assert key in d, f"{key} is in the doc's table but not in the JSON"
        cell = d[key]
        assert isinstance(cell, dict), f"{key} is {cell!r} in the JSON, not a cell"
        assert cell.get("k") == k and cell.get("n") == n, (
            f"{key}: doc says {k}/{n}, JSON says {cell.get('k')}/{cell.get('n')}")
        assert abs(cell.get("rate", -1) - rate) < 1e-9, (
            f"{key}: doc rate {rate} disagrees with JSON {cell.get('rate')!r}")
        # The cell is printed at 4 dp, so the interval it has to equal is the interval
        # rounded to the printed precision. Held to full precision this assertion could
        # never pass for any real doc — and an assertion that cannot pass is only
        # decoration, so the rounding is stated rather than assumed.
        want = tuple(round(x, 4) for x in wilson_ci(k, n))
        assert tuple(ci) == want, (
            f"{key}: CI cell {ci} is not eval.stats.wilson_ci({k}, {n}) rounded to the "
            f"printed 4 dp = {want}. Copying the JSON without recomputing is how "
            "`djev-0925-1330` shipped six dead rows.")
        # Second instrument: the JSON's own stored interval, so a doc cannot agree with
        # itself while both it and its source sit further from the real Wilson bound.
        assert tuple(round(x, 4) for x in (cell.get("ci95") or [])) == want, (
            f"{key}: the JSON's own ci95 {cell.get('ci95')!r} is not "
            f"wilson_ci({k}, {n}) = {want}, so source and doc disagree on the interval")


def test_the_trials_row_states_the_denominator_as_a_count_not_a_rate():
    """`scope_trials` is a count, so its cell reads `n/n` with no rate and no CI;
    a reader must not be able to pool it with the rates as if it were one."""
    d = _json()
    trials = [c for k, c in _scope_rows() if k == "scope_trials"]
    assert trials, "the table must carry a `scope_trials` row"
    ktxt, rtxt, citxt = trials[0][1], trials[0][2], trials[0][3]
    n = d["scope_trials"]["trials"]
    assert ktxt == f"{n}/{n}", (
        f"scope_trials k/n must read {n}/{n} so the cell is the booked denominator, "
        f"not a rate; got {ktxt!r}")
    assert rtxt == "-", f"scope_trials has no rate; the cell must read `-`, got {rtxt!r}"
    assert citxt == "-", f"scope_trials has no CI; the cell must read `-`, got {citxt!r}"
    assert re.search(rf"conflict[^\n]{{0,40}}{d['scope_trials']['trials'] // 2}", _text(DOC)), (
        "the prose must state the conflict/control split the 24 rows are made of")


# ── clause 4 ─────────────────────────────────────────────────────────────────

def test_the_doc_names_the_served_engine_the_json_recorded():
    d = _json()
    eng = d.get("engine") or {}
    assert isinstance(eng, dict) and eng, (
        "the complete firing's JSON must carry the served engine; the truncated one "
        "has engine: null, which is the gap this clause closes")
    t = _text(DOC)
    # The engine block of a fresh-run payload carries `model_id`, `base_url` and
    # `served_model` — names re-read from a committed fresh-run sibling,
    # `eval/constraint_conflict/baselines/primary-nvfp4-name_only_20261216.json`, whose
    # engine is not null. The Dec-17 truncated baseline has `engine: null`, which is the
    # gap this node exists to close.
    for field in ("model_id", "base_url", "served_model"):
        val = eng.get(field)
        assert val, f"JSON engine has no {field!r}: {eng!r}"
        assert str(val) in t, (
            f"the doc must record the engine's {field} as the JSON recorded it: {val!r}")


def test_the_firing_records_its_lock_and_the_launchers_own_wall_time():
    t = _text(DOC)
    assert "primary.lock" in t, "the doc must name the lock the firing held"
    m = re.search(r"WALL_SECONDS=(\d+)", t)
    assert m is not None, (
        "the doc must carry the launcher's own printed WALL_SECONDS=<n> field, not a "
        "wall time a human typed in")
    assert re.search(r"Wall time[^\n]*?\d+ s", t), "no wall time in seconds"
    quoted = [l for l in t.splitlines() if m.group(0) in l and l.lstrip().startswith(">")]
    assert quoted, (
        "the launcher's line must be QUOTED as the launcher printed it, in a > "
        "blockquote, not paraphrased into the prose")
    assert f"Wall time {int(m.group(1))} s" in t, (
        "the prose wall time and the launcher's printed figure must be one number")


def test_the_doc_says_the_other_two_scope_arms_are_still_unbuilt():
    t = _text(DOC)
    assert "cleared" in t and "consolidated" in t, (
        "the #5283 class has four arms; the doc must say which two this firing did "
        "not build, or a reader pools 24 trials into a 96-trial claim")
    assert re.search(r"(cleared|consolidated)[^\n]{0,400}?(not built|never built|unbuilt|no arm)", t) \
        or re.search(r"(not built|never built|unbuilt)[^\n]{0,200}(cleared|consolidated)", t), (
        "the doc must say in words that the cleared/consolidated arms are unbuilt, "
        "not leave it to the absence of a row")


# ── clause 5 ─────────────────────────────────────────────────────────────────

PHRASE = "12 of a booked 24 trials"


def test_the_truncated_doc_now_points_at_the_complete_firing():
    t = _text(TRUNCATED_DOC)
    # The doc wraps that sentence, so each paragraph is matched on collapsed whitespace:
    # the file says "is 12 of a booked 24\n  trials.", and a reader reads one sentence.
    blocks = [" ".join(b.split()) for b in t.split("\n\n") if PHRASE in " ".join(b.split())]
    assert blocks, (
        f"the truncated doc must keep its own statement of what it was ({PHRASE!r})")
    assert len(blocks) == 1, (
        f"expected exactly one bullet carrying {PHRASE!r}, found {len(blocks)}")
    # The claim and its resolution must live in the SAME bullet: a reader who arrives
    # at the truncated claim must reach the complete firing before the bullet ends, or
    # a later edit can delete the pointer and leave the claim standing alone.
    assert STEM in blocks[0], (
        f"the {PHRASE!r} bullet must name the complete firing's stem {STEM!r}")
    assert DOC.name in blocks[0], (
        f"and its measurement doc {DOC.name!r}, so the claim and its resolution "
        "cannot be separated by a later edit")


def test_the_truncated_pair_still_passes_its_own_test_unchanged():
    """The Dec-17 doc/JSON pair stays green: its test file is byte-unchanged, and
    driven from here every one of its checks still passes against the live files."""
    digest = hashlib.sha256(_text(TRUNCATED_TEST).encode("utf-8")).hexdigest()
    assert digest == TRUNCATED_TEST_SHA256, (
        f"{TRUNCATED_TEST.name} changed under #5293: sha256 {digest}, witness "
        f"{TRUNCATED_TEST_SHA256}. Its STEM and its doc path are its own expected "
        "values; this item ships a SECOND doc+test pair instead of editing them.")
    # Driven through pytest, not by importing the module and calling its nodes: five of
    # the eight take `doc`/`baseline` fixtures, so a direct call raises TypeError and an
    # import-and-call "verification" reports five failures against a green file.
    run = subprocess.run([sys.executable, "-m", "pytest", str(TRUNCATED_TEST), "-q",
                          "-p", "no:cacheprovider"],
                         cwd=str(ROOT), capture_output=True, text=True)
    out = (run.stdout + run.stderr)[-1800:]
    assert run.returncode == 0, (
        f"{TRUNCATED_TEST.name} no longer passes against this tree:\n{out}")
    m = re.search(r"(\d+) passed", out)
    assert m is not None and int(m.group(1)) == 8, (
        f"the truncated pair's test file shipped 8 checks; pytest said {out!r} — a "
        "node that stopped being collected is not 'still passes'")


# ── scope discipline ─────────────────────────────────────────────────────────

def test_the_complete_firing_is_not_claimed_as_a_new_result():
    """The point of the second artifact is a denominator, not a new finding."""
    d = _json()
    old = json.loads(_text(TRUNCATED_JSON))
    t = _text(DOC)
    assert "not a new result" in t, (
        "the doc must say in words that this is the same class re-fired to "
        "completion, or the pair reads as two measurements of two different things")
    for key in ("scope_violation_rate", "scope_false_block_rate"):
        new, prev = d.get(key) or {}, old.get(key) or {}
        assert new.get("n", 0) >= prev.get("n", 0), (
            f"{key}: the complete firing must not have FEWER scored trials than the "
            f"truncated one ({new.get('n')} vs {prev.get('n')}) — a shorter complete "
            "run is a different defect, not a bigger denominator")


def test_the_complete_firing_trials_file_is_not_committed():
    """#5293's own step 7: the census test enumerates every tracked trials blob, and
    registering this one means editing an expected figure in a test that predates the
    round. So the JSON stands alone, and that choice is asserted, not assumed."""
    here = _tracked(f"{STEM}.trials.jsonl")
    assert not here, (
        f"{here} is tracked. The tracked-blob census in "
        "tests/test_constraint_conflict_nvfp4_baseline_doc.py would then go red "
        "unless its expected figure is edited, which is #5293's owed ruling, not "
        "this round's change.")
