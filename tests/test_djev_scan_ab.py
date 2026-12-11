"""Tests for `scripts/djev_scan_ab.py` — the runner and scorer for #4888's four-draw
quiet-window `--djev-scan` A/B (#5110).

Four things are pinned here that the arm's own tests deliberately left open
(`tests/test_djev_scan_arm.py` says the A/B "is owed after landing and is not run here"):

  * **The dry run is the contract the operator reads.** Four commands, one pair per
    condition, the ON pair carrying `--djev-scan 64`, the OFF pair carrying no flag, and
    nothing under a `nightly-*` label. A draw that joined the nightly series would be read
    as a nightly by every trend reader globbing `nightly-*.json`.
  * **The two fire-gates each have exactly one reader.** `loadavg_1min` goes through
    `app.host_metrics._load_average` and nothing else; liveness goes through
    `scripts.automod.backlog.live_rounds_by_item` and nothing else. The tests patch those
    two functions *in their own modules*, so a reader that was reimplemented inline (an
    `os.stat` of a marker dir, an `import psutil`) would not be reached and the test fails.
  * **Pairing refuses rather than imputes.** Each side is the per-query mean of its two
    replicate draws; an id on one side only, or missing from one replicate, is an error.
  * **The statistics are borrowed.** `mcmemar_exact` is imported from
    `scripts/eval_trend_stats.py` and the class-(a) subset is re-derived by
    `eval/entity_seed_headroom.classify`, so the derived `n` moves when the artifact moves —
    which is the assertion that proves it is not a carried count.

Process boundaries these tests sit across, each with its node below:

  * `subprocess` → the `eval/run_eval.py` child process (argv shape, four draws in order,
    and that a gate refusal launches nothing): `test_a_quiet_host_with_no_live_round_...`,
    `test_dry_run_prints_the_four_paired_commands_and_launches_nothing`.
  * the JSON artifact on disk written by that child, whose filename is
    `<label>-<%Y%m%d-%H%M%S>.json`: `test_the_prefix_glob_books_a_draw_by_its_own_label_...`.
  * `psutil.getloadavg` behind `app.host_metrics`, and the automod state directory behind
    `scripts.automod.backlog`: the two `..._reads_the_single_..._reader_...` nodes.
  * the knowledge graph behind `eval/entity_seed_headroom.classify`: a throwaway in-memory
    join behind a `_query` shim, the same shape `tests/test_djev_scan_arm.py` uses — no
    test here opens a real store, and `resolve_name` is patched because it reads the live
    alias table and entity registry, which no unit test owns.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.host_metrics as host_metrics  # noqa: E402
import eval.entity_seed_headroom as headroom  # noqa: E402
import scripts.automod.backlog as automod_backlog  # noqa: E402
import scripts.djev_scan_ab as ab  # noqa: E402
from scripts.eval_trend_stats import mcmemar_exact  # noqa: E402
from workers.sources.automod_regression import LATENCY_BUDGET_MS  # noqa: E402

SRC = (ROOT / "scripts" / "djev_scan_ab.py").read_text(encoding="utf-8")
DAY = "20261211"

# ── the fixture: six queries, four draws, every number chosen to be checkable ─
#
# id        gold              OFF  on_a   on_b   class-(a)?
# alpha     Alpha Entity      miss hit    hit    yes  -> a clean gain
# bravo     Bravo Entity      miss hit    miss   yes  -> pooled 0.5, decided by the rule
# charlie   Charlie Entity    hit  hit    hit    -    -> no change (not a miss, so not a)
# delta     Delta Entity      hit  miss   miss   -    -> a clean loss
# echo      Echo Entity       miss miss   miss   yes  -> reachable and still missed
# foxtrot   Foxtrot Entity    miss miss   miss   no   -> reachable by NO join: class-(b)
SCENARIO = (
    ("alpha", "Alpha Entity", False, True, True),
    ("bravo", "Bravo Entity", False, True, False),
    ("charlie", "Charlie Entity", True, True, True),
    ("delta", "Delta Entity", True, False, False),
    ("echo", "Echo Entity", False, False, False),
    ("foxtrot", "Foxtrot Entity", False, False, False),
)
REACHABLE = {"Alpha Entity", "Bravo Entity", "Echo Entity"}
#: OFF latency is 1000 ms per query and ON is 2000 ms, over 2 engine requests per query:
#: 500 ms per canvas request, 3800 ms of room under the 4,800 ms nightly budget, so 7
#: whole requests (224 candidates) fit and the 8th (225 candidates) does not.
OFF_MS, ON_MS, REQUESTS = 1000.0, 2000.0, 2.0
#: The scan block an ON record carries, as `attach_djev_scan_arm` writes it.
SCAN = {"asked_n": 64, "candidates": 300, "dropped": 236, "unlabelled": 0, "yes": 1,
        "requests": 2, "answered": True, "cap": 64, "chunk_size": 32,
        "cross_chunk": True, "no_response": 0, "error": None}


class FakeGraph:
    """The three class-(a) joins, behind the `_query` shim `app.kg_store` offers.

    Real SQL semantics, no store path: `classify` only ever calls `_query`, and this
    answers the edges doc-join for the golds in `reachable` and nothing for the rest, so
    the derived subset is set here rather than carried by the runner.
    """

    def __init__(self, reachable: "frozenset[str] | set[str]" = REACHABLE):
        self.reachable = set(reachable)
        self.path = Path("/tmp/fake-kg-for-djev-scan-ab.sqlite")
        self.calls = 0

    def stats(self) -> dict:
        return {"entities": 4, "edges_active": 3, "edges_total": 4,
                "facts": 2, "aliases": 0}

    def _query(self, sql, params):
        self.calls += 1
        if "FROM facts_idx" in sql:
            return []                      # the fact join reaches nothing in this fixture
        if "source_doc IN" in sql:         # the edges doc-join: (gold, gold) + hit docs
            gold, docs = params[0], list(params[2:])
            if gold in self.reachable and any(d == "doc/hit.md" for d in docs):
                return [(1,)]
            return []
        return []                          # the 1-hop seed scope reaches nothing here


def _scan(**over) -> dict:
    out = dict(SCAN)
    out.update(over)
    return out


def make_artifact(side: str, *, drop=(), latency_ms: tuple[float, float] = (OFF_MS, ON_MS),
                  scan: dict | None = None) -> dict:
    on = side in ab.ON_SIDES
    records = []
    for rid, gold, off_hit, on_a, on_b in SCENARIO:
        if rid in drop:
            continue
        hit = off_hit if not on else (on_a if side == "on_a" else on_b)
        rec = {
            "id": rid, "query": f"what is {gold}?", "category": "test",
            "expected": {"entities": [gold], "docs": ["doc/gold.md"]},
            "scoring": {"entity_hit": hit},
            "seeds_extracted": [],
            "latency_ms": latency_ms[1] if on else latency_ms[0],
            "result_summary": {"doc_paths_top10": ["doc/hit.md"], "n_docs": 1},
        }
        if on:
            rec[ab.DJEV_SCAN_KEY] = _scan() if scan is None else scan
        records.append(rec)
    return {"label": ab.label_for(DAY, side),
            "djev_scan": ab.ON_DRAW_N if on else 0,
            "leg": "dev", "corpus_ok": True,
            "records": records}


def make_draws(**per_side) -> dict:
    """The four draws; `per_side` passes keyword overrides to one side, e.g. `on_b=...`."""
    return {side: make_artifact(side, **per_side.get(side, {})) for side in ab.SIDES}


@pytest.fixture()
def patched_resolver(monkeypatch):
    """`resolve_name` reads the live alias table and entity registry; pin it to identity."""
    monkeypatch.setattr(headroom, "resolve_name", lambda name: (name, True))


def score_of(draws, store=None):
    return ab.score_draws(draws, store=store if store is not None else FakeGraph())


# ── clause 1: the dry run prints the four paired commands and launches nothing ─

@pytest.fixture()
def no_launch(monkeypatch):
    """Anything that would spawn the eval child process is recorded, never run.

    It returns a success-shaped result so a run that reaches it keeps going and every launch
    in the batch is recorded, and the recorder is genuinely the launcher the runner reaches
    because `run_draws` resolves `subprocess.run` at call time — pinned by
    `test_the_recorder_a_test_installs_is_the_launcher_the_runner_reaches`. Without that,
    every `assert no_launch == []` below would be a tautology, not an assertion.
    """
    calls: list = []

    class Recorded:
        returncode = 0
        stdout = "[info] wrote a baseline"
        stderr = ""

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        return Recorded()

    monkeypatch.setattr(ab.subprocess, "run", record)
    return calls


@pytest.fixture()
def quiet_host(monkeypatch):
    """Both fire-gates satisfied: a still box and no live automod round."""
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [0.9, 0.9, 0.9])
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item", lambda ids: {})


def test_the_recorder_a_test_installs_is_the_launcher_the_runner_reaches(
        quiet_host, no_launch, tmp_path, monkeypatch, capsys):
    """The node that makes every `assert no_launch == []` in this file failable.

    A gate refusal returns before any launch, so on its own a refusal test passes whether or
    not the patched launcher is the one the runner would call: bind `runner: Callable =
    subprocess.run` at def time (as an earlier draft of this runner did) and the patch lands
    on a function nothing calls, while four real `eval/run_eval.py` children sit behind it.
    This node sends a PASSING gate through the same `main` and requires the recorder to have
    been reached, once per draw, with the four commands in the paired order.
    """
    monkeypatch.setattr(ab, "EVAL_BASELINES_DIR", tmp_path)
    assert ab.main(["--day", DAY], store=FakeGraph()) == ab.EXIT_SCORE
    assert len(no_launch) == 4, (
        f"the recorder was reached {len(no_launch)} time(s) of 4 — if it is not the launcher "
        "the runner resolves, every 'launches nothing' assertion in this file is unfailable")
    assert [list(args[0]) for args, _ in no_launch] == ab.draw_commands(DAY)


def test_dry_run_prints_the_four_paired_commands_and_launches_nothing(no_launch, capsys):
    rc = ab.main(["--dry-run", "--day", DAY])
    out = capsys.readouterr().out
    assert rc == ab.EXIT_OK
    assert no_launch == [], "a dry run must not invoke eval"
    commands = [ln for ln in out.splitlines() if "run_eval.py" in ln]
    assert len(commands) == 4, f"expected exactly four draw commands, got:\n{out}"
    for line, side in zip(commands, ab.SIDES):
        assert str(ab.EVAL_SCRIPT) in line
        assert f"--label djevscan-{DAY}-{side}" in line, line
        on_flag = "--djev-scan" in line
        assert on_flag == (side in ab.ON_SIDES), line
    assert "--djev-scan 64" in out
    assert "nightly" not in out.lower(), "a djevscan draw must never write a nightly label"


def test_dry_run_exits_zero_and_prints_nothing_but_the_header_and_four_commands(
        no_launch, capsys):
    assert ab.main(["--dry-run", "--day", DAY]) == ab.EXIT_OK
    out = capsys.readouterr().out
    assert len([ln for ln in out.splitlines() if "run_eval.py" in ln]) == 4
    assert ab.render_commands(ab.draw_commands(DAY)).splitlines() == \
        [ln for ln in out.splitlines() if "run_eval.py" in ln]


def test_the_four_draw_commands_are_accepted_by_the_real_eval_parser():
    """The other half of the subprocess boundary: argv a test invented is a claim about the
    child, so here the four commands are handed to `eval/run_eval.py`'s own parser — the
    `build_parser` that exists precisely so a test can read its real defaults.

    A driver that printed a flag the child does not take, a cap `_djev_scan_n` would
    refuse, or a label argparse never sees, fails here rather than at 03:00 in a quiet window
    with four draws already spent. Importing the parser is not importing the runner's config
    into the RUNNER: the ban in this file's docstring is on the runner's imports, and
    `test_the_on_cap_and_chunk_are_restatements_pinned_to_the_eval_source` keeps that ban on
    the module under test, not on the tests.
    """
    import eval.run_eval as ev
    defaults = ev.build_parser().parse_args([])
    # argv[0] is the interpreter and argv[1] the script path; the parser sees only what follows
    # them, which is exactly the argv the child will be handed.
    parsed = [ev.build_parser().parse_args(cmd[2:]) for cmd in ab.draw_commands(DAY)]
    assert [p.label for p in parsed] == [ab.label_for(DAY, s) for s in ab.SIDES]
    assert [p.djev_scan for p in parsed] == [0, 0, ab.ON_DRAW_N, ab.ON_DRAW_N], \
        "the OFF pair must stay at the parser's own default, which is production parity"
    assert defaults.djev_scan == 0, "an OFF draw is the parser's default, not a flag we pass"
    for p in parsed:
        assert (p.limit, p.seed_top_k) == (defaults.limit, defaults.seed_top_k), \
            "a draw that moves a retrieval knob is not measuring the same corpus as the nightly"
        assert p.notes.startswith("djev-scan A/B draw ")


def test_the_draw_argv_leaves_every_other_knob_at_the_eval_default(no_launch):
    """The two sides may differ only in the scan flag: any other difference between the
    pairs measures that difference, not the arm."""
    off, on = ab.draw_argv("djevscan-x-off", on=False), ab.draw_argv("djevscan-x-on_a", on=True)
    assert on[len(off):] == ["--djev-scan", "64"]
    assert [a for a in off if a.startswith("--") ] == ["--label", "--notes"]
    assert "--limit" not in off and "--no-graph" not in off


def test_the_on_cap_and_chunk_are_restatements_pinned_to_the_eval_source():
    """`ON_DRAW_N`/`SCAN_CHUNK` are literals here because importing `run_eval` drags the
    engine's config, so the only thing that can keep them honest is a test that reads the
    eval source as TEXT (never as an import)."""
    eval_src = (ROOT / "eval" / "run_eval.py").read_text(encoding="utf-8")
    assert re.search(rf"^DJEV_SCAN_DEFAULT_N = {ab.ON_DRAW_N}$", eval_src, re.M), \
        "DJEV_SCAN_DEFAULT_N moved and the A/B's ON cap was not re-pinned"
    assert re.search(rf"^DJEV_SCAN_CHUNK = {ab.SCAN_CHUNK}$", eval_src, re.M), \
        "DJEV_SCAN_CHUNK moved and the budget extrapolation's packing is stale"
    imports = [ln.strip() for ln in SRC.splitlines()
               if ln.strip().startswith(("import ", "from "))]
    assert not any("run_eval" in ln for ln in imports), \
        "the runner must shell run_eval, never import it"
    assert "runpy" not in SRC and "importlib" not in SRC


# ── clause 2: the two fire-gates, one reader each, and a refusal names which ───

def test_refuses_a_contended_host_and_names_the_loadavg_condition(monkeypatch, no_launch,
                                                                  capsys):
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [9.9, 8.0, 7.0])
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item", lambda ids: {})
    rc = ab.main(["--day", DAY])
    out = capsys.readouterr().out
    assert rc == ab.EXIT_GATE != ab.EXIT_OK
    assert "loadavg" in out and "9.90" in out
    assert no_launch == [], "a contended draw can never be booked as a draw"
    assert "REFUSED" in out


def test_refuses_while_an_automod_round_is_live_and_names_the_round(monkeypatch, no_launch,
                                                                    capsys):
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [1.2, 1.1, 1.0])
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item",
                        lambda ids: {4242: "round SM_20261211_180706 gate"})
    rc = ab.main(["--day", DAY])
    out = capsys.readouterr().out
    assert rc == ab.EXIT_GATE
    assert "round-live" in out and "SM_20261211_180706" in out
    assert no_launch == []


def test_both_failed_gates_are_reported_never_short_circuited(monkeypatch, no_launch,
                                                              capsys):
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [12.0, 11.0, 10.0])
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item",
                        lambda ids: {7: "round SM_x landing"})
    assert ab.main(["--day", DAY]) == ab.EXIT_GATE
    out = capsys.readouterr().out
    assert "loadavg" in out and "round-live" in out, \
        "an operator gets every reason not to draw, not one at a time"


def test_a_reading_with_no_load_average_is_a_hold_not_a_pass(monkeypatch, no_launch, capsys):
    """`_load_average` returns None when psutil cannot read it; "unknown" is not "quiet"."""
    monkeypatch.setattr(host_metrics, "_load_average", lambda: None)
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item", lambda ids: {})
    assert ab.main(["--day", DAY]) == ab.EXIT_GATE
    assert "no reading" in capsys.readouterr().out


def test_the_loadavg_gate_reads_the_single_host_metrics_reader(monkeypatch):
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [3.4, 5.0, 6.0])
    assert ab.loadavg_1min() == 3.4, "the 1-min element is the one the gate is written in"
    assert "import psutil" not in SRC and "psutil.getloadavg" not in SRC, \
        "an inline psutil call would be a second reader of the same number"
    assert SRC.count("_load_average()") == 1, "the gate must read the one reader once"


def test_the_liveness_gate_reads_the_single_backlog_reader_with_the_ab_item(monkeypatch):
    seen: list = []
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item",
                        lambda ids: seen.append(list(ids)) or {})
    assert ab.live_rounds() == {}
    assert seen == [[ab.AB_ITEM_ID]]
    assert "live_rounds_by_item(" in SRC and SRC.count("live_rounds_by_item(") == 1
    for banned in ("ROUNDS_DIR", "gate_marker", "land_marker", "current.json"):
        assert banned not in SRC, \
            f"stat-ing {banned} here would be a second liveness reader that can disagree"


def test_both_readers_answer_on_this_box_under_their_real_signatures():
    """The nodes above patch the two readers; this one does not, and it is what catches a
    signature or shape change before a quiet window does. Both are real reads of this box:
    its load average through `psutil`, and its automod state directory through the backlog
    reader — which is why it asserts types and the key space, not contents: whether a round
    happens to be live during a test run is not a fact any test may pin.
    """
    avg = ab.loadavg_1min()
    assert isinstance(avg, float) and avg >= 0.0
    live = ab.live_rounds()
    assert isinstance(live, dict)
    assert all(isinstance(k, int) and isinstance(v, str) for k, v in live.items()), \
        "a refusal formats this dict, so a changed value type would break the message"
    failures = ab.gate_failures(ab.AB_ITEM_ID)
    assert isinstance(failures, list)
    assert all("loadavg" in f or "round-live" in f for f in failures), \
        "every failure line names the condition it refuses on"


def test_a_liveness_reader_that_raises_is_a_hold(monkeypatch):
    def boom(ids):
        raise OSError("state dir unreadable")
    monkeypatch.setattr(host_metrics, "_load_average", lambda: [0.4, 0.4, 0.4])
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item", boom)
    failures = ab.gate_failures(ab.AB_ITEM_ID)
    assert len(failures) == 1 and "round-live" in failures[0] and "OSError" in failures[0]


def test_a_quiet_host_with_no_live_round_takes_all_four_draws_and_publishes(
        monkeypatch, tmp_path, capsys, patched_resolver, quiet_host):
    """The whole subprocess seam: readers pass, four children run in order, each writing
    `<label>-<stamp>.json`, and the verdict is published from what they left on disk.

    The directory is redirected by rebinding the module's `EVAL_BASELINES_DIR`, which is both
    what the parser defaults to and where the real child writes: the child takes no
    output-directory flag, so this is the only way the test's write location can be the same
    fact production is relying on.
    """
    monkeypatch.setattr(ab, "EVAL_BASELINES_DIR", tmp_path)
    seen: list[list[str]] = []

    def fake_child(cmd, **kwargs):
        seen.append(list(cmd))

        class Res:
            returncode = 0
            stdout = "[info] wrote a baseline"
            stderr = ""
        from datetime import datetime
        label = cmd[cmd.index("--label") + 1]
        (tmp_path / f"{label}-{datetime.now():%Y%m%d-%H%M%S}.json").write_text(
            json.dumps(make_artifact(label.rsplit("-", 1)[1])), encoding="utf-8")
        return Res()

    rc = ab.main(["--day", DAY, "--out", str(tmp_path / "verdict.md")],
                 runner=fake_child, store=FakeGraph())
    out = capsys.readouterr().out
    assert rc == ab.EXIT_OK, out
    assert [c[c.index("--label") + 1] for c in seen] == \
        [ab.label_for(DAY, s) for s in ab.SIDES], "the four draws run in the paired order"
    assert [("--djev-scan" in c) for c in seen] == [False, False, True, True]
    assert (tmp_path / "verdict.md").exists() and (tmp_path / "verdict.json").exists()
    assert len(list(tmp_path.glob(f"djevscan-{DAY}-*-*.json"))) == 4
    assert "REFUSED" not in out and "CANNOT SCORE" not in out


def test_a_failing_draw_stops_the_ab_rather_than_scoring_three_artifacts(
        monkeypatch, tmp_path, capsys, quiet_host):
    monkeypatch.setattr(ab, "EVAL_BASELINES_DIR", tmp_path)

    seen: list[str] = []

    def child(cmd, **kwargs):
        seen.append(cmd[cmd.index("--label") + 1])

        class Res:
            returncode = 3 if "--djev-scan" in cmd else 0
            stdout = ""
            stderr = "engine unreachable"
        return Res()

    assert ab.main(["--day", DAY], runner=child, store=FakeGraph()) == ab.EXIT_DRAW_FAILED
    out = capsys.readouterr().out
    assert "DRAW FAILED" in out and ab.label_for(DAY, "on_a") in out
    assert seen == [ab.label_for(DAY, s) for s in ("off", "off_b", "on_a")], \
        "the A/B stops at the first failed draw: pressing on to on_b would spend an engine " \
        "on a pair whose mate is already gone"
    assert not list(tmp_path.glob("*verdict*")), \
        "a stopped A/B publishes nothing: a verdict over three artifacts would be read as "\
        "the paired result the item asks for"


def test_a_read_directory_that_is_not_where_a_draw_is_written_is_refused_before_the_gates(
        no_launch, tmp_path, capsys, monkeypatch):
    """`--baselines-dir` steers reads, because the child has no output-directory knob. Taking
    a draw while reading anywhere else would book four artifacts the scorer never looks at, or
    score stale ones under a matching label, so the run is refused and told which flag reads a
    copied set. A quiet host is no defence: the draws would be real.

    The load reader RAISES rather than reporting a still box, which is what makes the
    "refused before the gates" claim in this node's name failable — with a passing gate
    installed the ordering would be unobservable and the refusal could be read either way.
    """
    def loud():
        raise AssertionError("the fire-gates must not be read for a run this node refuses")
    monkeypatch.setattr(ab, "loadavg_1min", loud)
    monkeypatch.setattr(automod_backlog, "live_rounds_by_item", loud)
    elsewhere = tmp_path / "copied-set"
    elsewhere.mkdir()
    assert ab.main(["--day", DAY, "--baselines-dir", str(elsewhere)]) == ab.EXIT_GATE
    out = capsys.readouterr().out
    assert "REFUSED" in out and "--score-only" in out
    assert str(elsewhere) in out and str(ab.EVAL_BASELINES_DIR) in out
    assert no_launch == [], "a draw that could never be scored must not be taken"


def test_score_only_may_read_a_copied_set_because_it_takes_no_draw(
        monkeypatch, tmp_path, capsys, patched_resolver):
    """The other edge of the same rule: a read adds no load and writes no draw, so the
    directory is the operator's to choose — which is what `--score-only --day` over a copied
    set is for."""
    for side in ab.SIDES:
        (tmp_path / f"{ab.label_for(DAY, side)}-20261211-070000.json").write_text(
            json.dumps(make_artifact(side)), encoding="utf-8")
    assert ab.main(["--score-only", "--day", DAY, "--baselines-dir", str(tmp_path),
                    "--out", str(tmp_path / "v.md")], store=FakeGraph()) == ab.EXIT_OK
    assert (tmp_path / "v.md").exists()


# ── clause 3: paired by records[].id, pooled per query, refused rather than imputed ─

def test_each_side_is_pooled_as_the_per_query_mean_of_its_two_draws():
    draws = make_draws()
    per = {side: ab.records_by_id(side, draws[side]) for side in ab.SIDES}
    assert ab.side_means(per, ["bravo"], ab.OFF_SIDES, ab._entity_hit) == {"bravo": 0.0}
    assert ab.side_means(per, ["bravo"], ab.ON_SIDES, ab._entity_hit) == {"bravo": 0.5}
    assert ab.side_means(per, ["alpha"], ab.ON_SIDES, ab._entity_hit) == {"alpha": 1.0}
    assert ab._bits({"bravo": 0.5, "alpha": 1.0, "delta": 0.0},
                    ["bravo", "alpha", "delta"]) == [1, 1, 0], \
        "the line is majority: a half-hit of two draws is a hit on EITHER side, which is "\
        "exactly why the tie count is published beside the rate"
    assert ab.ties_at_majority({"bravo": 0.5, "alpha": 1.0}) == 1


def test_the_pooled_entity_hit_rates_are_the_claim_and_are_reported_for_both_sides():
    score = score_of(make_draws())
    e = score["entity_hit"]
    assert score["n_paired"] == 6
    assert e["off_rate"] == pytest.approx(2 / 6) and e["on_rate"] == pytest.approx(3 / 6)
    assert e["off_mean"] == pytest.approx(2 / 6) and e["on_mean"] == pytest.approx(2.5 / 6), \
        "the rate mean and the majority-pooled rate are different readings of the same "\
        "draws (bravo is a half-hit) and the verdict prints both, labelled"
    assert e["off_hits"] == 2 and e["on_hits"] == 3
    assert e["ties_off"] == 0 and e["ties_on"] == 1, \
        "bravo is the one query the majority rule decides, and that is published"


def test_an_id_on_one_side_only_refuses_the_delta_rather_than_imputing_it():
    draws = make_draws()
    draws["on_b"]["records"] = [r for r in draws["on_b"]["records"] if r["id"] != "echo"]
    with pytest.raises(ab.UnpairableIds) as got:
        score_of(draws)
    msg = str(got.value)
    assert "echo" in msg and "on_b" in msg
    assert "refusing the delta rather than imputing" in msg


def test_an_id_missing_from_one_replicate_of_a_side_is_refused_too():
    """A mean of one is not a mean of two, so a hole inside one side is the same refusal."""
    draws = make_draws(off={"drop": ("foxtrot",)})
    with pytest.raises(ab.UnpairableIds) as got:
        score_of(draws)
    assert "foxtrot" in str(got.value) and "off" in str(got.value)


def test_the_refusal_is_reported_by_the_scorer_path_with_its_own_exit_code(
        monkeypatch, tmp_path, capsys, patched_resolver):
    """`--score-only` skips the fire-gates (a read adds no load) but cannot score a
    half-drawn A/B, and says so with a nonzero exit."""
    for side in ab.SIDES:
        (tmp_path / f"{ab.label_for(DAY, side)}-20261211-070000.json").write_text(
            json.dumps(make_artifact(side, drop=("alpha",) if side == "on_a" else ())),
            encoding="utf-8")
    rc = ab.main(["--score-only", "--day", DAY, "--baselines-dir", str(tmp_path),
                  "--out", str(tmp_path / "v.md")], store=FakeGraph())
    assert rc == ab.EXIT_SCORE
    out = capsys.readouterr().out
    assert "CANNOT SCORE" in out and "alpha" in out
    assert not (tmp_path / "v.md").exists()


def test_a_verdict_is_published_with_n_a_when_the_on_records_carry_no_scan_block(
        patched_resolver, tmp_path):
    """An artifact records its cap at the top level, so `require_real_labels` accepts a draw
    whose records carry no per-query scan block at all. The two p-values come from `hit` alone,
    so that verdict is still worth publishing; what must not happen is a crash on a mean nobody
    recorded, or the same absence printed as `0.0` — an unrecorded counter has to read `n/a`.
    """
    n_records = len(make_artifact("off")["records"])
    for side in ab.SIDES:
        for n in (1, 2):
            art = make_artifact(side)
            for rec in art["records"]:
                rec.pop(ab.DJEV_SCAN_KEY, None)
            (tmp_path / f"{ab.label_for(DAY, side)}-20261211-07000{n}.json").write_text(
                json.dumps(art), encoding="utf-8")
    score = ab.score_draws(ab.load_draws(tmp_path, DAY), store=FakeGraph())
    assert score["scan"]["missing_scan_count"] == 2 * n_records
    assert score["scan"]["asked_n_mean"] is None
    assert score["budget_break"]["value"] is None, \
        "the break point needs the candidates-per-request slope, which no record carries here"
    assert score["mcnemar_full"]["n"] == n_records, "the claim leg is still derivable"
    rc = ab.main(["--score-only", "--day", DAY, "--baselines-dir", str(tmp_path),
                  "--out", str(tmp_path / "v.md")], store=FakeGraph())
    assert rc == ab.EXIT_OK, "an unmeasured counter is reported, not a crashed run"
    md = (tmp_path / "v.md").read_text(encoding="utf-8")
    assert "asked_n n/a" in md and "asked_n 0.0" not in md
    assert f"no `{ab.DJEV_SCAN_KEY}` block on" in md
    assert "stops fitting the budget" not in md


def test_an_on_side_whose_artifact_records_no_scan_is_not_booked_as_an_on_draw():
    draws = make_draws()
    draws["on_b"][ab.DJEV_SCAN_KEY] = 0
    with pytest.raises(ab.DrawMislabelled) as got:
        score_of(draws)
    assert "on_b" in str(got.value) and ab.DJEV_SCAN_KEY in str(got.value)


def test_an_off_side_whose_artifact_records_a_scan_is_not_booked_as_an_off_draw():
    draws = make_draws()
    draws["off_b"][ab.DJEV_SCAN_KEY] = ab.ON_DRAW_N
    with pytest.raises(ab.DrawMislabelled) as got:
        score_of(draws)
    assert "off_b" in str(got.value)


def test_a_nightly_labelled_artifact_is_never_booked_as_a_draw():
    draws = make_draws()
    draws["off"]["label"] = "nightly-20261211"
    with pytest.raises(ab.DrawMislabelled) as got:
        score_of(draws)
    assert "nightly" in str(got.value)


def test_the_prefix_glob_books_a_draw_by_its_own_label_not_by_a_newer_neighbor(tmp_path):
    """`run_eval` appends its own timestamp, so a label is a prefix. The trailing hyphen is
    what stops `…-off` booking `…-off_b`'s artifact when that one happens to be newer."""
    off = tmp_path / f"djevscan-{DAY}-off-20261211-060000.json"
    off_b = tmp_path / f"djevscan-{DAY}-off_b-20261211-070000.json"
    off.write_text("{}", encoding="utf-8")
    off_b.write_text("{}", encoding="utf-8")
    os.utime(off, (1_700_000_000, 1_700_000_000))
    os.utime(off_b, (1_900_000_000, 1_900_000_000))
    assert ab.find_artifact(tmp_path, f"djevscan-{DAY}-off") == off
    with pytest.raises(ab.AbScoreError):
        ab.find_artifact(tmp_path, f"djevscan-{DAY}-on_a")


# ── clause 4: borrowed McNemar, re-derived class-(a), both p-values with their n ─

def test_mcnemar_is_the_imported_implementation_not_a_second_one():
    assert ab.mcmemar_exact is mcmemar_exact
    assert "from scripts.eval_trend_stats import mcmemar_exact" in SRC
    for banned in ("math.comb", "pmf", "binom"):
        assert banned not in SRC.lower(), f"{banned} here would be a second McNemar"


def test_exact_p_over_the_full_paired_delta_is_the_claim():
    score = score_of(make_draws())
    full = score["mcnemar_full"]
    assert (full["b"], full["c"], full["m"], full["n"]) == (1, 2, 3, 6), \
        "delta is the one loss and alpha plus bravo are the two gains, over all six queries"
    assert full["p"] == pytest.approx(1.0)
    assert full["exact"] is True
    assert full["n"] == score["n_paired"] == 6
    assert full == mcmemar_exact([0, 0, 1, 1, 0, 0], [1, 1, 1, 0, 0, 0])


def test_the_class_a_subset_is_re_derived_from_the_scored_off_artifact(
        patched_resolver):
    score = score_of(make_draws())
    ca = score["class_a"]
    assert ca["ok"] is True
    assert ca["miss_n"] == 4, "alpha, bravo, echo and foxtrot are the OFF entity misses"
    assert ca["n"] == 3 and ca["ids"] == ["alpha", "bravo", "echo"], \
        "foxtrot is reachable by no join, so it is class-(b) and out of the subset"
    assert ca["kg_path"].endswith("fake-kg-for-djev-scan-ab.sqlite"), \
        "the joined graph is named, because the graph moves nightly"
    assert score["class_a_paired_ids"] == ["alpha", "bravo", "echo"]
    sub = score["mcnemar_class_a"]
    assert (sub["b"], sub["c"], sub["m"], sub["n"]) == (0, 2, 2, 3)
    assert sub["p"] == pytest.approx(0.5)


def test_the_derived_subset_moves_with_the_artifact_so_it_cannot_be_a_carried_count(
        patched_resolver):
    """The proof that clause 4 asks for: change what the OFF artifact's records can reach,
    and the published `n` and id set change with them."""
    narrow = score_of(make_draws(), store=FakeGraph(reachable={"Echo Entity"}))
    assert narrow["class_a"]["n"] == 1
    assert narrow["class_a"]["ids"] == ["echo"]
    assert narrow["mcnemar_class_a"]["c"] == 0
    assert narrow["mcnemar_class_a"]["p"] == pytest.approx(1.0)


def test_the_derived_n_and_id_set_are_printed_beside_the_full_paired_n(patched_resolver,
                                                                      capsys):
    score = score_of(make_draws())
    verdict = ab.render_verdict(score, day=DAY)
    assert f"derived class-(a) n = {score['class_a']['n']}" in verdict
    for rid in ("alpha", "bravo", "echo"):
        assert rid in verdict
    assert "foxtrot" not in verdict.split("## The cost")[0], \
        "the class-(b) miss must not be folded into the mechanism check"
    assert f"n = {score['n_paired']}" in verdict
    assert "re-derived from the scored OFF artifact" in verdict
    assert "`b` is zero by construction" in verdict, \
        "a subset of OFF misses makes the exact test a sign test on gains; the reader is told"


def test_the_class_a_off_bits_are_zero_by_construction_so_b_cannot_be_filled(
        patched_resolver):
    """The falsifiable form of the sentence the verdict prints about class (a).

    The subset is built from the OFF artifact's entity MISSES, so a member's OFF bit is a zero
    before any comparison and McNemar's `b` cell (OFF-hit and ON-miss) is empty by definition.
    That leaves `c` as the whole of the subset's movement, which is why the verdict sends the
    efficacy claim to the full paired delta instead of letting a subset p read as a two-sided
    test. `REACHABLE` is the fixture's own set of golds the graph could have surfaced, so the
    subset here is non-empty by construction and the assertions below can actually fail.
    """
    score = score_of(make_draws())
    ids = set(score["class_a"]["ids"])
    assert ids, "the fixture must yield a non-empty class-(a) subset for this to mean anything"
    assert ids <= set(score["ids"]), "the subset is a subset of the paired ids"
    for side in ab.OFF_SIDES:
        per = ab.records_by_id(side, make_artifact(side))
        assert all(ab._entity_hit(per[i]) == 0 for i in ids), \
            f"an OFF hit in {side} inside the subset means the subset was not derived from " \
            "the OFF artifact's entity misses"
    assert score["mcnemar_class_a"]["b"] == 0, \
        "with every OFF bit a zero there is no OFF-hit-and-ON-miss cell to fill"
    assert score["mcnemar_full"]["n"] == score["n_paired"], \
        "the claim leg stays the full paired delta, not the subset"
    verdict = ab.render_verdict(score, day=DAY)
    assert "the full paired delta above is the claim" in verdict, \
        "a subset p must not read as an efficacy result: the verdict names which leg carries it"


def test_a_graph_that_cannot_be_joined_publishes_no_class_a_p_and_no_standing_in(
        patched_resolver):
    class Broken:
        path = Path("/tmp/fake-kg-for-djev-scan-ab.sqlite")

        def stats(self):
            return {}

        def _query(self, sql, params):
            raise RuntimeError("no such table: edges")

    score = score_of(make_draws(), store=Broken())
    assert score["class_a"]["ok"] is False
    assert "RuntimeError" in score["class_a"]["reason"]
    assert score["mcnemar_class_a"] is None
    verdict = ab.render_verdict(score, day=DAY)
    assert "NOT DERIVED" in verdict
    assert "no earlier count" in verdict.lower() or "not at all" in verdict.lower()
    assert score["mcnemar_full"]["n"] == 6, "the claim leg is scored whatever the join does"


# ── clause 5: latency against the imported budget, and the scan's own counters ───

def test_the_budget_is_the_imported_nightly_constant_and_not_a_copy():
    assert ab.BUDGET_MS == LATENCY_BUDGET_MS["nightly"] == 4800.0
    assert ab.BUDGET_CONTEXT == "nightly"
    assert "4800" not in SRC.split("LATENCY_BUDGET_MS[")[0], \
        "the budget arrives by import from workers/sources/automod_regression.py"


def test_per_query_mean_latency_is_reported_for_both_sides_against_the_budget(
        patched_resolver):
    score = score_of(make_draws())
    lat = score["latency"]
    assert lat["off"]["mean_ms"] == OFF_MS and lat["on"]["mean_ms"] == ON_MS
    assert lat["delta_ms"] == 1000.0
    assert lat["off_over_budget"] is False and lat["on_over_budget"] is False
    assert lat["off"]["n"] == lat["on"]["n"] == 6
    verdict = ab.render_verdict(score, day=DAY)
    assert "OFF 1000.0 ms (n=6/6)" in verdict and "ON 2000.0 ms (n=6/6)" in verdict
    assert "4,800" in verdict
    assert "mean of the per-query replicate rates" in verdict \
        and "majority-pooled per query" in verdict


def test_the_budget_verdict_flips_when_a_draw_is_over_it(patched_resolver):
    draws = make_draws(on_a={"latency_ms": (OFF_MS, 5000.0)},
                       on_b={"latency_ms": (OFF_MS, 5000.0)})
    lat = score_of(draws)["latency"]
    assert lat["on"]["mean_ms"] == 5000.0 and lat["on_over_budget"] is True
    assert lat["off_over_budget"] is False


def test_the_candidate_count_that_breaks_the_budget_is_derived_from_the_two_draws():
    brk = ab.budget_break_candidates(off_ms=OFF_MS, on_ms=ON_MS,
                                     requests_per_query=REQUESTS)
    assert brk["cost_per_request_ms"] == 500.0
    assert brk["requests_inside"] == 7 and brk["last_inside"] == 224
    assert brk["value"] == 225, "7 requests fit (224 candidates); the 8th does not"
    assert brk["chunk"] == ab.SCAN_CHUNK and brk["budget_ms"] == 4800.0
    verdict = ab.render_verdict(score_of(make_draws()), day=DAY)
    assert "225 candidates" in verdict and "224 candidates inside" in verdict
    assert "500.0 ms per engine request" in verdict


def test_no_budget_extrapolation_is_offered_when_a_cost_cannot_be_derived():
    assert ab.budget_break_candidates(off_ms=OFF_MS, on_ms=2000.0,
                                      requests_per_query=0)["value"] is None
    assert ab.budget_break_candidates(off_ms=OFF_MS, on_ms=OFF_MS,
                                      requests_per_query=REQUESTS)["value"] is None
    assert ab.budget_break_candidates(off_ms=None, on_ms=ON_MS,
                                      requests_per_query=REQUESTS)["value"] is None
    over = ab.budget_break_candidates(off_ms=6000.0, on_ms=7000.0,
                                      requests_per_query=REQUESTS)
    assert over["value"] == 0, "OFF is already past the budget, so nothing fits"


def test_a_record_with_no_latency_is_named_and_stops_the_extrapolation(
        patched_resolver):
    draws = make_draws()
    for rec in draws["on_b"]["records"]:
        if rec["id"] == "echo":
            rec["latency_ms"] = None
    score = score_of(draws)
    assert score["latency"]["on"]["n"] == 5
    assert score["latency"]["on"]["n_expected"] == 6
    assert score["latency"]["on"]["missing_ids"] == ["echo"]
    assert score["budget_break"]["value"] is None
    verdict = ab.render_verdict(score, day=DAY)
    assert "echo" in verdict and "cannot be" in verdict


def test_per_query_asked_n_dropped_answered_and_unlabelled_are_reported(patched_resolver):
    score = score_of(make_draws())
    scan = score["scan"]
    assert scan["n_on_records"] == 12, "6 queries x 2 ON draws"
    assert (scan["asked_n_mean"], scan["candidates_mean"], scan["dropped_mean"],
            scan["unlabelled_mean"]) == (64.0, 300.0, 236.0, 0.0)
    assert scan["answered_share"] == 1.0 and scan["requests_mean"] == 2.0
    assert scan["cap_seen"] == [ab.ON_DRAW_N]
    verdict = ab.render_verdict(score, day=DAY)
    for needle in ("asked_n 64.0", "dropped 236.0", "unlabelled 0.0", "answered 1.000",
                   "candidates 300.0", "cap seen [64]"):
        assert needle in verdict, needle


def test_an_on_run_whose_engine_never_answered_is_shown_as_a_measured_outage(
        patched_resolver):
    dead = _scan(answered=False, yes=0, unlabelled=64, no_response=2)
    score = score_of(make_draws(on_a={"scan": dead}, on_b={"scan": dead}))
    assert score["scan"]["answered_share"] == 0.0
    assert score["scan"]["unlabelled_mean"] == 64.0
    assert score["scan"]["no_response_total"] == 24
    assert "measured an outage" in ab.render_verdict(score, day=DAY)


# ── clause 6: what the verdict says about itself, and what it must not carry ──────

def test_the_verdict_names_the_decide_shaped_distinction_and_not_a_rank_pool(
        patched_resolver):
    verdict = ab.render_verdict(score_of(make_draws()), day=DAY)
    assert "1345" in verdict
    assert "decide" in verdict.lower()
    assert "not a widened rank pool" in verdict.lower()
    assert f"{ab.SCAN_CHUNK} questions to a canvas request" in verdict
    assert "RANK_MAX_N" in verdict, "the reason the pool cannot widen is the 16-row ceiling"
    assert f"ceil(N/{ab.SCAN_CHUNK})" in verdict


def test_no_carried_figure_appears_in_the_verdict_or_in_the_runner_source(
        patched_resolver):
    """Every banned string is a number this A/B was asked NOT to publish: the class-(a)
    count carried from an earlier artifact, and the 1-hop pool widths carried from #4677
    with no committed artifact behind them."""
    verdict = ab.render_verdict(score_of(make_draws()), day=DAY)
    for banned in ("144", "482", "1890", "14/22", "n=14", "0.013", "0.057"):
        assert banned not in verdict, f"the verdict publishes carried figure {banned}"
        assert banned not in SRC, f"{banned} is hard-coded in the runner"
    assert re.search(r"(?<![\d.])14(?![\d.])", SRC) is None, \
        "a bare 14 in the source is a class-(a) count standing in for the derived one"


def test_the_published_figures_are_read_out_of_the_scored_artifacts(patched_resolver):
    """Two scenarios with different draws must print different numbers, or the verdict is
    a template."""
    base = ab.render_verdict(score_of(make_draws()), day=DAY)
    moved_scan = {"asked_n": 32, "candidates": 300, "dropped": 268, "unlabelled": 12,
                  "yes": 0, "requests": 1, "answered": True}
    moved = ab.render_verdict(score_of(make_draws(
        on_a={"latency_ms": (OFF_MS, 3000.0), "scan": _scan(**moved_scan)},
        on_b={"latency_ms": (OFF_MS, 3000.0), "scan": _scan(**moved_scan)})), day=DAY)
    assert "ON 3000.0 ms" in moved and "ON 2000.0 ms" in base
    assert "asked_n 32.0" in moved and "asked_n 64.0" in base
    assert "unlabelled 12.0" in moved and "unlabelled 0.0" in base
    assert "dropped 268.0" in moved and "dropped 236.0" in base


def test_the_published_json_carries_the_same_figures_the_markdown_prints(
        tmp_path, patched_resolver):
    score = score_of(make_draws())
    paths = ab.publish(score, day=DAY, out=tmp_path)
    assert paths["markdown"].read_text(encoding="utf-8") == \
        ab.render_verdict(score, day=DAY)
    data = json.loads(paths["json"].read_text(encoding="utf-8"))
    assert data["day"] == DAY and data["on_draw_n"] == ab.ON_DRAW_N
    assert data["mcnemar_full"] == score["mcnemar_full"]
    assert data["class_a"]["ids"] == score["class_a"]["ids"]
    assert data["sides"] == list(ab.SIDES)
