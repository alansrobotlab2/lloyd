"""#879 — bound and de-noise the #67 semantic resolution run.

Four contracts in `semantic-entity-resolution.py` that nothing held before:

- **what enters the pool**: `.md`-suffixed and date-shaped names are note
  filenames, not entities. 8.61 % and 3.43 % of the live candidate pool had one
  (`semantic-entity-candidates-2026-09-08.jsonl`, 566,170 pairs), and
  `out.sort` put them at the TOP, so they dominated every `--limit` slice and
  40 of the proposals the sweep was handed.
- **what the run may select**: without a score floor, `--limit 2000` was
  charging LLM budget against a 566,170-pair pool of which only 6,863 score
  ≥ 4.0. The floor makes the work bounded, and the run must say what it did.
- **whether the output survives**: the dated proposals file was opened `"w"`
  and `semantic-proposals-latest.jsonl` — the only path the sweep reads — was
  re-pointed at it every run, so a proposal the sweep had not reached simply
  disappeared with the next run.
- **whether the docs match the box**: the skill described a pool, a limit and a
  timeout that the live task does not use.

The seam that matters is between two processes: #67 (weekly, proposes) and the
sweep (every 15 min, disposes), which meet only through
`semantic-proposals-latest.jsonl` and the sweep's own ledger. Those tests below
therefore write through the real emitter and read back through the sweep's real
loader, not through a mock of either.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MEMORY = ROOT / "scripts" / "memory"
sys.path.insert(0, str(ROOT))
VAULT_SKILL = Path.home() / "obsidian" / "skills" / "semantic-entity-resolution" / "SKILL.md"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, str(MEMORY / filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ser = _load("ser_under_test", "semantic-entity-resolution.py")
sweep = _load("sweep_under_test", "entity-resolution-sweep.py")

SCRIPT = MEMORY / "semantic-entity-resolution.py"

# Synthetic entity names chosen so each pair really does pass candidate
# generation's own signals (shared 5-char normalized prefix), which is what
# makes "the pair is absent" a statement about the filter and not about
# bucketing.
MD_PAIR = ("knowledge-library", "knowledge-library.md")
DATE_PAIR = ("2026-09-08-daily-note", "2026-09-08-daily-notes")
MD_ON_OTHER_SIDE = ("qwen3-tts-voice-cloning", "qwen3-tts-voice-cloning.md")
KEEP_PAIR = ("intel-pipeline-config", "intel-pipeline-config notes")

ENTITIES = list(dict.fromkeys([*MD_PAIR, *DATE_PAIR, *MD_ON_OTHER_SIDE, *KEEP_PAIR]))


def _candidates(entities=None, neighbors=None):
    return ser.generate_candidates(
        entities or ENTITIES, {}, neighbors or {}
    )


def _pairs(candidates):
    return {(c["a"], c["b"]) for c in candidates}


# ---------------------------------------------------------------------------
# clause 1 + 2: candidate generation drops artifact name shapes
# ---------------------------------------------------------------------------


def test_artifact_name_shape_recognises_both_classes():
    assert ser.is_artifact_name("knowledge-library.md")
    assert ser.is_artifact_name("2026-09-08-daily-note")
    assert ser.is_artifact_name("2026-09-08")


def test_artifact_name_shape_does_not_eat_real_entities():
    # A bare leading year is not a date, and a hyphenated 'md' is not an extension.
    assert not ser.is_artifact_name("2026 Roadmap")
    assert not ser.is_artifact_name("readme-md")
    assert not ser.is_artifact_name("Markdown Syntax")
    assert not ser.is_artifact_name("Qwen3-TTS")


def test_generation_yields_no_pair_that_is_the_other_plus_md():
    """clause 1 — one entity name equal to the other plus `.md`."""
    got = _pairs(_candidates())
    assert got, "test is vacuous unless generation produced candidates"
    for a, b in got:
        assert not (a + ".md" == b or b + ".md" == a), (a, b)
    assert MD_PAIR not in got
    assert MD_ON_OTHER_SIDE not in got


def test_generation_yields_no_date_shaped_pair():
    """clause 2 — no side matches ^\\d{4}-\\d{2}-\\d{2}."""
    pat = re.compile(r"^\d{4}-\d{2}-\d{2}")
    got = _candidates()
    assert got, "test is vacuous unless generation produced candidates"
    for c in got:
        assert not pat.match(c["a"]) and not pat.match(c["b"]), c
    assert DATE_PAIR not in _pairs(got)


def test_filter_does_not_drop_real_duplicates():
    """Generation keeps a genuine variant, and only about generation.

    This pair scores below the default floor, so surviving the FILTER does not
    mean it gets judged — selection is a separate rule, pinned by
    test_no_candidate_below_the_floor_is_selected and by the main() tests below.
    """
    assert KEEP_PAIR in _pairs(_candidates())
    selected, _above, _skipped = ser.select_candidates(_candidates())
    assert KEEP_PAIR not in {(c["a"], c["b"]) for c in selected}


# ---------------------------------------------------------------------------
# clause 3: the written candidate file is clean under the cited check
# ---------------------------------------------------------------------------


def _run_cited_check(path: Path) -> tuple[int, int, int]:
    """The exact counting code the item's acceptance check uses."""
    pat = re.compile(r"^\d{4}-\d{2}-\d{2}")
    tot = md = dt = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        c = json.loads(line)
        tot += 1
        if c["a"].endswith(".md") or c["b"].endswith(".md"):
            md += 1
        if pat.match(c["a"]) or pat.match(c["b"]):
            dt += 1
    return tot, md, dt


def test_freshly_written_candidate_file_is_clean(tmp_path):
    """clause 3 — 0 `.md`-suffixed and 0 date-shaped pairs, by the cited check."""
    candidates = _candidates()
    assert candidates
    f = tmp_path / "semantic-entity-candidates-2099-01-01.jsonl"
    with f.open("w") as fh:
        for c in candidates:
            fh.write(json.dumps(c) + "\n")
    tot, md, dt = _run_cited_check(f)
    assert tot > 0
    assert (md, dt) == (0, 0)


# ---------------------------------------------------------------------------
# clause 4: emitted proposals carry no artifact rows
# ---------------------------------------------------------------------------


def _proposal(canonical, variant, confidence=0.9, action="merge"):
    return {
        "canonical": canonical, "variant": variant, "action": action,
        "verdict": "same", "confidence": confidence, "reason": "test",
        "guard_reason": None, "cached": False,
        "proposed_at": "2026-09-12T00:00:00+00:00",
    }


def test_proposal_filter_drops_md_rows_from_both_sides():
    kept = ser.filter_artifact_proposals([
        _proposal("knowledge-library", "knowledge-library.md"),
        _proposal("knowledge-library.md", "knowledge-library"),
        _proposal("2026-09-08-daily-note", "2026-09-08-daily-notes"),
        _proposal("intel-pipeline", "intel-pipeline config", action="alias_only"),
    ])
    assert [p["canonical"] for p in kept] == ["intel-pipeline"]


def test_written_proposal_file_holds_no_md_row(tmp_path):
    """clause 4 — the file a run writes, not just the in-memory list."""
    run_log = tmp_path / "semantic-proposals-2099-01-01.jsonl"
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"
    emitted = ser.filter_artifact_proposals([
        _proposal("knowledge-library", "knowledge-library.md"),
        _proposal("intel-pipeline", "intel-pipeline config"),
    ])
    ser.emit_proposals(emitted, run_log=run_log, cumulative=cumulative, latest=latest)
    rows = [json.loads(l) for l in run_log.read_text().splitlines() if l.strip()]
    assert rows
    for r in rows:
        assert not r["canonical"].endswith(".md") and not r["variant"].endswith(".md"), r


# ---------------------------------------------------------------------------
# clause 5 + 6: the score floor is a knob, and the default is where the
# --limit slice already happened to land
# ---------------------------------------------------------------------------


def _cand(a, b, score):
    return {"a": a, "b": b, "score": score, "jaccard": 1.0,
            "shares_stem": True, "shared_neighbors": 0}


def test_min_score_flag_exists_and_defaults_to_four():
    args = ser.build_arg_parser().parse_args([])
    assert args.min_score == 4.0
    assert ser.build_arg_parser().parse_args(["--min-score", "0"]).min_score == 0.0


def test_no_candidate_below_the_floor_is_selected():
    """clause 5 — default floor."""
    pool = [_cand("a1", "b1", 9.0), _cand("a2", "b2", 4.0),
            _cand("a3", "b3", 3.9), _cand("a4", "b4", 0.1)]
    selected, above_floor, _skipped = ser.select_candidates(pool)
    assert [c["a"] for c in selected] == ["a1", "a2"]
    assert above_floor == 2


def test_min_score_zero_reopens_the_tail():
    """clause 6 — the floor is a knob, not a hard-coded cut."""
    pool = [_cand("a1", "b1", 9.0), _cand("a3", "b3", 3.9), _cand("a4", "b4", 0.1)]
    selected, above_floor, _skipped = ser.select_candidates(pool, min_score=0.0)
    assert [c["a"] for c in selected] == ["a1", "a3", "a4"]
    assert above_floor == 3


def test_floor_is_applied_before_the_limit_slice():
    """`--limit` must cut the eligible head, never reach below the floor."""
    pool = [_cand("a1", "b1", 9.0), _cand("a2", "b2", 5.0), _cand("a3", "b3", 1.0)]
    selected, above_floor, _skipped = ser.select_candidates(pool, min_score=4.0, limit=10)
    assert [c["a"] for c in selected] == ["a1", "a2"]
    assert above_floor == 2


def test_selection_drops_artifact_pairs_from_a_stale_pool():
    """`--from-candidates` skips generation, so selection is the second lock.

    Without it, re-judging a pool written before #879 would put the LLM budget
    straight back onto `.md` twins.
    """
    pool = [_cand("knowledge-library", "knowledge-library.md", 9.0),
            _cand("2026-09-08-note", "2026-09-08-notes", 8.0),
            _cand("intel-pipeline", "intel-pipeline config", 7.0)]
    selected, above_floor, _skipped = ser.select_candidates(pool, min_score=0.0)
    assert [c["a"] for c in selected] == ["intel-pipeline"]
    assert above_floor == 1


def test_cli_advertises_min_score():
    """The seam: the autonomy task invokes this by argv, not by calling main()."""
    out = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-400:]
    assert "--min-score" in out.stdout


# ---------------------------------------------------------------------------
# clause 7: one line, three numbers
# ---------------------------------------------------------------------------


def test_summary_line_reports_newly_judged_cached_and_remaining():
    line = ser.run_summary(newly_judged=1961, from_cache=39,
                           above_floor_total=6863, selected=2000, min_score=4.0)
    assert "newly_judged=1961" in line
    assert "from_cache=39" in line
    assert "above_floor_remaining=4863" in line
    assert line.count("\n") == 0


def test_summary_line_reports_a_drained_head_as_zero():
    line = ser.run_summary(newly_judged=81, from_cache=0,
                           above_floor_total=81, selected=81, min_score=4.0)
    assert "above_floor_remaining=0" in line


# ---------------------------------------------------------------------------
# clause 8 + 9: durability across runs, read back through the sweep's loader
# ---------------------------------------------------------------------------


def _paths(tmp_path):
    return (tmp_path / "semantic-proposals-2099-01-01.jsonl",
            tmp_path / "semantic-proposals-cumulative.jsonl",
            tmp_path / "semantic-proposals-latest.jsonl")


def test_run_n_proposal_still_readable_after_run_n_plus_one(tmp_path):
    """clause 8 — crosses the process seam: emitted by #67's code, read by the
    sweep's real `load_semantic_proposals`, which only ever reads the -latest
    path."""
    run1, run2 = tmp_path / "p-1.jsonl", tmp_path / "p-2.jsonl"
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                       run_log=run1, cumulative=cumulative, latest=latest)
    ser.emit_proposals([_proposal("qwen3-tts", "qwen 3 tts")],
                       run_log=run2, cumulative=cumulative, latest=latest)

    seen = sweep.load_semantic_proposals(tmp_path)
    pairs = {(r["canonical"], r["variant"]) for r in seen}
    assert ("intel-pipeline", "intel-pipeline config") in pairs, \
        "run N's proposal vanished from semantic-proposals-latest.jsonl"
    assert ("qwen3-tts", "qwen 3 tts") in pairs


def test_pair_appears_once_after_two_runs(tmp_path):
    """clause 9 — restating a proposal refreshes it, never duplicates it."""
    run1, run2 = tmp_path / "p-1.jsonl", tmp_path / "p-2.jsonl"
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config", 0.8)],
                       run_log=run1, cumulative=cumulative, latest=latest)
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config", 0.93)],
                       run_log=run2, cumulative=cumulative, latest=latest)
    seen = sweep.load_semantic_proposals(tmp_path)
    hits = [r for r in seen if (r["canonical"], r["variant"]) == ("intel-pipeline", "intel-pipeline config")]
    assert len(hits) == 1, hits
    assert float(hits[0]["confidence"]) == 0.93
    assert hits[0]["first_seen_at"] and hits[0]["last_seen_at"]


def test_cumulative_file_is_what_latest_points_at(tmp_path):
    _, cumulative, latest = _paths(tmp_path)
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                       run_log=tmp_path / "p.jsonl", cumulative=cumulative, latest=latest)
    assert latest.is_symlink()
    assert Path(latest.readlink()).name == cumulative.name


# ---------------------------------------------------------------------------
# #3122: one date's judging spans several invocations — the dated files
# must describe the whole date, not only the last invocation
# ---------------------------------------------------------------------------


def test_two_invocations_on_one_dated_file_leave_every_proposal(tmp_path):
    """clause 2 — two `emit_proposals` calls given the SAME dated run_log.

    The skill's recipe (`--limit 20` calibration, then the derived slice via
    `--from-candidates`) invokes the emitter once per invocation on one UTC
    date, and `run_log.open("w")` left only the last call's proposals in the
    dated file: run_67_20261021_174238 reported 68 proposals and the dated
    file held 26 rows. Both calls' rows must stand in the dated file — a pair
    the second call restates appears twice there, its invocation's own row
    each time — while the durable record the sweep loads through `latest`
    still holds that pair exactly once.
    """
    run_log, cumulative, latest = _paths(tmp_path)
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config", 0.8)],
                       run_log=run_log, cumulative=cumulative, latest=latest)
    ser.emit_proposals([_proposal("qwen3-tts", "qwen 3 tts", 0.9),
                        _proposal("intel-pipeline", "intel-pipeline config", 0.93)],
                       run_log=run_log, cumulative=cumulative, latest=latest)

    rows = [json.loads(l) for l in run_log.read_text().splitlines() if l.strip()]
    assert [(r["canonical"], r["variant"]) for r in rows] == [
        ("intel-pipeline", "intel-pipeline config"),
        ("qwen3-tts", "qwen 3 tts"),
        ("intel-pipeline", "intel-pipeline config"),
    ], "the dated file must hold every invocation's rows, in write order"

    cum = [json.loads(l) for l in cumulative.read_text().splitlines() if l.strip()]
    keys = [(r["canonical"], r["variant"]) for r in cum]
    assert len(keys) == 2 and len(set(keys)) == 2, \
        f"the cumulative record must hold each (canonical, variant) once, got {keys}"
    restated = [r for r in cum
                if (r["canonical"], r["variant"]) == ("intel-pipeline", "intel-pipeline config")]
    assert float(restated[0]["confidence"]) == 0.93, "the refresh still wins in the record"

    assert latest.is_symlink() and Path(latest.readlink()).name == cumulative.name
    seen = sweep.load_semantic_proposals(tmp_path)
    assert {(r["canonical"], r["variant"]) for r in seen} == {
        ("intel-pipeline", "intel-pipeline config"), ("qwen3-tts", "qwen 3 tts")}


def test_from_candidates_judging_leaves_the_candidate_file_per_invocation(
        tmp_path, monkeypatch):
    """clause 3 — the candidate path is the ONE dated file that stays per-invocation.

    Step 1 of the skill's recipe writes the dated candidate file; step 3 judges
    against it via `--from-candidates`. If that write were appended to, the fed-
    back pool would carry every pair twice and a second `--limit` slice would
    charge the budget for the same pairs twice (#3122's scope guard on
    `CANDIDATE_LOG.open("w")`). Drive generation, then the judging invocation,
    then a second generation over the same date, and the file must hold exactly
    the pairs generation selected — unchanged, once each, after all three.
    """
    cand = tmp_path / "semantic-entity-candidates-2099-01-01.jsonl"
    _drive_main(tmp_path, monkeypatch, ["--skip-judge"])          # step 1: write pool
    written = cand.read_text()
    rows = [l for l in written.splitlines() if l.strip()]
    assert len(rows) == 2, (
        f"the synthetic pool must yield its 2 candidate pairs, got {len(rows)} — "
        "anything else makes the byte checks below vacuous")

    _drive_main(tmp_path, monkeypatch, ["--from-candidates", str(cand)])   # step 3
    assert cand.read_text() == written, \
        "the judging invocation rewrote or grew the dated candidate file"

    _drive_main(tmp_path, monkeypatch, ["--skip-judge"])          # second writing run
    assert cand.read_text() == written, (
        "two candidate-writing invocations must leave the selected pool ONCE — "
        "appending here would double the pool the next --from-candidates "
        "--limit slice runs over and charge the same pairs twice")


# ---------------------------------------------------------------------------
# #1410: a wiped accumulated record is announced, not merged into silently
# ---------------------------------------------------------------------------


def test_a_missing_cumulative_beside_an_earlier_dated_file_is_a_reset(tmp_path, capsys):
    """clause 1 — the 2026-09-23 shape: the data-root move took the cumulative
    record, the earlier run's dated file is still there, and the run reported
    "4 total" as if that were the history."""
    run_log, cumulative, latest = _paths(tmp_path)
    earlier = tmp_path / "semantic-proposals-2026-09-16.jsonl"
    earlier.write_text(json.dumps(_proposal("qwen3-tts", "qwen 3 tts")) + "\n")
    assert not cumulative.exists()

    counts = ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                                run_log=run_log, cumulative=cumulative, latest=latest)
    out = capsys.readouterr().out
    assert counts["reset"] is True and counts["reset_from"] == 0
    assert counts["cumulative"] == 1, "the merge still happens; the run's proposals are real"
    warn = [l for l in out.splitlines() if l.startswith("[warn]")]
    assert len(warn) == 1, out
    assert str(cumulative) in warn[0] and "0 rows" in warn[0]
    assert earlier.name in warn[0]


def test_an_emptied_cumulative_is_a_reset_too(tmp_path, capsys):
    """Truncated to nothing is the same loss as absent."""
    run_log, cumulative, latest = _paths(tmp_path)
    (tmp_path / "semantic-proposals-2026-09-16.jsonl").write_text(
        json.dumps(_proposal("qwen3-tts", "qwen 3 tts")) + "\n")
    cumulative.write_text("")
    counts = ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                                run_log=run_log, cumulative=cumulative, latest=latest)
    assert counts["reset"] is True
    assert "[warn]" in capsys.readouterr().out


def test_a_first_ever_run_and_a_present_record_are_not_a_reset(tmp_path, capsys):
    """clause 3 — the legitimate first-run state (no dated file at all) is not
    a loss, and neither is the ordinary run N+1 with the record in place. A
    check that fired here would be #1407's unsound proposal."""
    run_log, cumulative, latest = _paths(tmp_path)
    counts = ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                                run_log=run_log, cumulative=cumulative, latest=latest)
    assert counts["reset"] is False and not counts.get("reset")
    assert "[warn]" not in capsys.readouterr().out

    # Run N+1: the record is present, the dated file from run N sits beside it.
    counts = ser.emit_proposals([_proposal("qwen3-tts", "qwen 3 tts")],
                                run_log=tmp_path / "semantic-proposals-2099-01-02.jsonl",
                                cumulative=cumulative, latest=latest)
    assert counts["reset"] is False
    assert counts["cumulative"] == 2
    assert "[warn]" not in capsys.readouterr().out


def test_a_rerun_on_the_same_day_does_not_count_its_own_dated_file(tmp_path):
    """The dated file this run is about to overwrite is not evidence of an
    earlier run: a same-day re-run after a wipe with no OTHER dated file is a
    first run as far as the signal can tell, and must not cry loss."""
    run_log, cumulative, latest = _paths(tmp_path)
    run_log.write_text(json.dumps(_proposal("qwen3-tts", "qwen 3 tts")) + "\n")
    counts = ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                                run_log=run_log, cumulative=cumulative, latest=latest)
    assert counts["reset"] is False


def test_the_run_output_says_the_record_was_rebuilt_and_still_exits_zero(
        tmp_path, monkeypatch, capsys):
    """clause 2 — through main(): the healthy "N total in the accumulated
    record" line is still printed, but so is the rebuild, and the exit status
    is 0 so task #67 is not flipped to failed over a snapshot-recoverable
    loss."""
    (tmp_path / "semantic-proposals-2026-09-16.jsonl").write_text(
        json.dumps(_proposal("qwen3-tts", "qwen 3 tts")) + "\n")
    _drive_main(tmp_path, monkeypatch, [])   # asserts main() == 0
    out = capsys.readouterr().out
    assert "total in the accumulated record" in out
    assert "rebuilt from zero" in out, out
    assert "restore-data.sh" in out


def test_the_run_output_is_quiet_about_the_record_on_a_first_run(
        tmp_path, monkeypatch, capsys):
    _drive_main(tmp_path, monkeypatch, [])
    out = capsys.readouterr().out
    assert "rebuilt from zero" not in out and "[warn]" not in out


# ---------------------------------------------------------------------------
# clause 10: the sweep names what it has never evaluated
# ---------------------------------------------------------------------------


def _write_latest(tmp_path, proposals):
    (tmp_path / "semantic-proposals-latest.jsonl").write_text(
        "".join(json.dumps(p) + "\n" for p in proposals))


def test_sweep_plan_output_names_never_evaluated_proposals(tmp_path, capsys):
    """clause 10 — the count comes from a ledger the sweep itself persists."""
    _write_latest(tmp_path, [
        _proposal("intel-pipeline", "intel-pipeline config"),
        _proposal("qwen3-tts", "qwen 3 tts"),
    ])
    proposals, never = sweep.surface_semantic_proposals(tmp_path)
    out = capsys.readouterr().out
    assert len(proposals) == 2
    assert never == 2
    assert "never evaluated" in out
    assert "2 never evaluated" in out
    ledger = tmp_path / "semantic-proposals-seen.jsonl"
    assert ledger.exists(), "the count must come from state the sweep persists"


def test_sweep_reports_zero_never_on_the_next_plan(tmp_path, capsys):
    _write_latest(tmp_path, [_proposal("intel-pipeline", "intel-pipeline config")])
    sweep.surface_semantic_proposals(tmp_path)
    capsys.readouterr()
    proposals, never = sweep.surface_semantic_proposals(tmp_path)
    out = capsys.readouterr().out
    assert proposals and never == 0
    assert "0 never evaluated" in out


def test_sweep_names_only_the_newly_arrived_proposals(tmp_path, capsys):
    _write_latest(tmp_path, [_proposal("intel-pipeline", "intel-pipeline config")])
    sweep.surface_semantic_proposals(tmp_path)
    capsys.readouterr()
    _write_latest(tmp_path, [
        _proposal("intel-pipeline", "intel-pipeline config"),
        _proposal("qwen3-tts", "qwen 3 tts"),
    ])
    _, never = sweep.surface_semantic_proposals(tmp_path)
    capsys.readouterr()
    assert never == 1


def test_two_emitted_runs_reach_the_sweep_plan_line(tmp_path, capsys):
    """End to end across the seam: #67's emitter twice, then the sweep's plan line.

    This is the whole of #744 in one assertion — two runs happen, the sweep still
    sees both proposals, and it can say which of them it has not evaluated.
    """
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"
    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config")],
                       run_log=tmp_path / "p-1.jsonl", cumulative=cumulative, latest=latest)
    proposals, never = sweep.surface_semantic_proposals(tmp_path)
    assert [p["canonical"] for p in proposals] == ["intel-pipeline"]
    assert never == 1
    capsys.readouterr()

    ser.emit_proposals([_proposal("intel-pipeline", "intel-pipeline config"),
                        _proposal("qwen3-tts", "qwen 3 tts")],
                       run_log=tmp_path / "p-2.jsonl", cumulative=cumulative, latest=latest)
    proposals, never = sweep.surface_semantic_proposals(tmp_path)
    out = capsys.readouterr().out
    assert len(proposals) == 2, "run N's proposal must survive run N+1"
    assert never == 1, "only the newly arrived pair is unevaluated"
    assert "2 pairs awaiting review, 1 never evaluated" in out


def test_sweep_tolerates_a_missing_ledger_and_missing_proposals(tmp_path, capsys):
    proposals, never = sweep.surface_semantic_proposals(tmp_path)
    capsys.readouterr()
    assert (proposals, never) == ([], 0)


# ---------------------------------------------------------------------------
# the whole run, driven through main()
#
# Everything above tests functions; the acceptance clauses are about FILES a run
# writes and the LINE a run prints, and the only code that produces those is
# main(). These three drive main() with every production path and every external
# call redirected into tmp_path — argv in, candidate file, proposals and the
# summary line out.
# ---------------------------------------------------------------------------

# Synthetic pool, sized so each pair's fate is decided by the two rules under
# test rather than by bucketing: all three groups share a 5-char normalized
# prefix, and the neighbor sets give the first group exactly the 3 shared
# neighbors that lift it over the floor (0.75 jaccard + 1.0 stem + 3.0 = 4.75).
# score = jaccard*3 + (1.0 if shares_stem) + min(shared_neighbors,10)*0.3, and
# `pipeline`/`agent` are name stopwords, so the first pair tokenizes identically
# (jaccard 1.0) and shares 4 neighbors → 3.0 + 1.0 + 1.2 = 5.2. The qwen pair
# keeps its 4th token ("cloning"), so jaccard 0.75 → 3.25: a real pair the floor
# leaves out until --min-score says otherwise.
RUN_ENTITIES = [
    "intel-pipeline-config",          # real entity
    "intel-agent-pipeline-config",    # its real variant — clears the floor (5.2)
    "intel-pipeline-config.md",       # the twin — also 5.2, must never be judged
    "qwen3-tts-voice",                # real entity
    "qwen3-tts-voice cloning",        # real variant, 3.25: under the floor
]

RUN_NEIGHBORS = {
    "intel-pipeline-config": {"n1", "n2", "n3", "n4", "n5"},
    "intel-agent-pipeline-config": {"n1", "n2", "n3", "n4", "n6"},
    "intel-pipeline-config.md": {"n1", "n2", "n3", "n4", "n7"},
}

INTEL_PAIR = {"intel-pipeline-config", "intel-agent-pipeline-config"}
QWEN_PAIR = {"qwen3-tts-voice", "qwen3-tts-voice cloning"}


def _drive_main(tmp_path, monkeypatch, argv, confidence=0.93,
                entities=None, neighbors=None, written=None, definition=None,
                cache=None):
    """Run the real main() against tmp_path. Returns the pairs it judged.

    `written` collects the verdict records main would have appended;
    `definition` stands in for the facts-tree definition lookup; `cache` is the
    verdict cache the run loads, so a test can hand main records keyed on
    definitions it no longer has (#5248)."""
    monkeypatch.setattr(ser, "PIPELINE_ROOT", tmp_path)
    monkeypatch.setattr(ser, "CANDIDATE_LOG", tmp_path / "semantic-entity-candidates-2099-01-01.jsonl")
    monkeypatch.setattr(ser, "JUDGMENT_LOG", tmp_path / "judgments.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_LOG", tmp_path / "semantic-proposals-2099-01-01.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_CUMULATIVE", tmp_path / "semantic-proposals-cumulative.jsonl")
    monkeypatch.setattr(ser, "PROPOSAL_LATEST", tmp_path / "semantic-proposals-latest.jsonl")
    # Store, facts and verdicts are the outside world; the run under test must
    # not read or write any of them.
    monkeypatch.setattr(ser, "list_entities", lambda: list(entities or RUN_ENTITIES))
    monkeypatch.setattr(ser, "load_aliases", lambda: {})
    monkeypatch.setattr(ser, "load_graph", lambda: {"edges": []})
    monkeypatch.setattr(ser, "build_neighbors",
                        lambda graph: dict(neighbors if neighbors is not None else RUN_NEIGHBORS))
    # `already_aliased` is nested inside generate_candidates and reaches for the
    # KG store through this global; with no store it falls back to name equality,
    # which keeps the run off the live database entirely.
    monkeypatch.setattr(ser, "get_store", lambda: None, raising=False)
    monkeypatch.setattr(ser, "count_facts", lambda entity: 0)
    monkeypatch.setattr(ser, "load_verdict_cache", lambda *a, **k: dict(cache or {}))
    monkeypatch.setattr(ser, "append_verdict",
                        lambda rec, *a, **k: None if written is None else written.append(rec))
    monkeypatch.setattr(ser, "_definition", definition or (lambda entity: "a definition"))
    judged = []

    def fake_judge(pair, endpoint, model, timeout):
        judged.append({pair["a"], pair["b"]})
        return {"verdict": "same", "confidence": confidence, "reason": "test"}

    monkeypatch.setattr(ser, "judge_pair", fake_judge)
    monkeypatch.setattr(sys, "argv", ["semantic-entity-resolution.py", *argv])
    assert ser.main() == 0
    return judged


# ---------------------------------------------------------------------------
# #728: the verdict-cache key survives the nightly rewrite of the definition
# ---------------------------------------------------------------------------

DEF_B = "The CLI for driving Claude from a terminal."
# Longer than the key's cap, so the tail past it is a real region of the line.
BASE = ("Claude Code is Anthropic's agentic coding tool, run from the shell; "
        "it edits files, runs commands and drives the harness in this repo. ") * 3
assert len(" ".join(BASE.split())) > ser.DEFINITION_KEY_CHARS


def test_cache_key_ignores_case_whitespace_and_the_tail_past_the_cap():
    base = BASE
    reworded = ("  claude code IS anthropic's\n\tagentic   coding tool, run from the shell; "
                + BASE.split("; ", 1)[1].upper() + "x" * 400)
    assert ser.canonical_definition(base) == ser.canonical_definition(reworded)
    assert (ser._cache_key("Claude Code", "Claude", base, DEF_B)
            == ser._cache_key("Claude Code", "Claude", reworded, DEF_B))
    # Symmetric in the pair, with each definition following its own name.
    assert (ser._cache_key("Claude", "Claude Code", DEF_B, base)
            == ser._cache_key("Claude Code", "Claude", base, DEF_B))


def test_cache_key_still_moves_on_a_substantively_different_definition():
    base = BASE
    other = "Claude Code is a VS Code extension for reviewing pull requests. " * 3
    assert (ser._cache_key("Claude Code", "Claude", base, DEF_B)
            != ser._cache_key("Claude Code", "Claude", other, DEF_B))
    # A change past the cap is invisible to the key on purpose: the tail is
    # what the extractor churns, and the hash says so too.
    assert ser.definition_hash(base + " " + "y" * 300) == ser.definition_hash(base)


def test_a_miss_is_attributed_to_the_side_whose_definition_moved():
    ha, hb = ser.definition_hash("a"), ser.definition_hash("b")
    prior = {"a": "X", "b": "Y", "def_a": ha, "def_b": hb, "verdict": "same"}
    assert ser.attribute_miss(None, "X", "Y", ha, hb) == "new_pair"
    assert ser.attribute_miss(prior, "X", "Y", "deadbeef", hb) == "a_changed"
    assert ser.attribute_miss(prior, "X", "Y", ha, "deadbeef") == "b_changed"
    assert ser.attribute_miss(prior, "X", "Y", "deadbeef", "cafebabe") == "both_changed"
    # The label names the pair's own side; the prior's columns are matched by
    # name, so a record stored the other way round still attributes X's move.
    assert ser.attribute_miss(prior, "Y", "X", hb, "deadbeef") == "b_changed"
    assert ser.attribute_miss(prior, "Y", "X", "deadbeef", ha) == "a_changed"
    legacy = {"a": "X", "b": "Y", "key": "raw-text-key", "verdict": "same"}
    assert ser.attribute_miss(legacy, "X", "Y", ha, hb) == "pre_728_record"


def test_a_written_verdict_carries_both_definition_hashes(tmp_path, monkeypatch, capsys):
    """The record stores the hashes main keyed on, so the next run's miss on
    this pair can name the side that moved; and the run report counts the
    reasons."""
    written = []
    judged = _drive_main(tmp_path, monkeypatch, [], written=written,
                         definition=lambda entity: f"def of {entity}")
    assert judged == [INTEL_PAIR]
    assert "cache misses by reason: {'new_pair': 1}" in capsys.readouterr().out
    (rec,) = written
    assert rec["def_a"] == ser.definition_hash(f"def of {rec['a']}")
    assert rec["def_b"] == ser.definition_hash(f"def of {rec['b']}")
    assert rec["key"] == ser._cache_key(rec["a"], rec["b"], f"def of {rec['a']}", f"def of {rec['b']}")
    assert ser.verdicts_by_pair({rec["key"]: rec})[frozenset((rec["b"], rec["a"]))] is rec


def test_run_writes_a_clean_pool_judges_only_above_the_floor_and_reports_it(
        tmp_path, monkeypatch, capsys):
    """clauses 3, 4, 5 and 7, through the code a run actually executes."""
    judged = _drive_main(tmp_path, monkeypatch, [])
    out = capsys.readouterr().out

    # clause 3 — the file main wrote, measured by the cited check.
    pool = tmp_path / "semantic-entity-candidates-2099-01-01.jsonl"
    tot, md, dt = _run_cited_check(pool)
    assert tot == 2, [json.loads(l) for l in pool.read_text().splitlines()]
    assert (md, dt) == (0, 0)

    # clause 5 — the 4.75 artifact twin is absent AND the 1.75 real pair is
    # unjudged: the floor, not the filter, is what left the pair out.
    assert judged == [INTEL_PAIR]
    assert QWEN_PAIR not in judged

    # clause 7 — one line, three numbers, printed by main.
    summary = [l for l in out.splitlines() if l.startswith("[summary]")]
    assert len(summary) == 1, out
    assert "newly_judged=1" in summary[0]
    assert "from_cache=0" in summary[0]
    assert "above_floor_remaining=0" in summary[0]

    # clause 4 — what the sweep will be handed.
    seen = sweep.load_semantic_proposals(tmp_path)
    assert [p["canonical"] for p in seen] == ["intel-pipeline-config"]
    for p in seen:
        assert not p["canonical"].endswith(".md") and not p["variant"].endswith(".md")


def test_min_score_zero_from_the_command_line_judges_the_low_scoring_pair(
        tmp_path, monkeypatch, capsys):
    """clause 6 at the seam that matters: argv, not a call into a helper."""
    judged = _drive_main(tmp_path, monkeypatch, ["--min-score", "0"])
    out = capsys.readouterr().out
    assert QWEN_PAIR in judged, "the floor is not a knob if 0 does not open the tail"
    assert len(judged) == 2, judged
    assert "newly_judged=2" in out


def test_limit_cuts_the_eligible_head_and_reports_what_is_left(
        tmp_path, monkeypatch, capsys):
    """`--limit` after the floor, so the remaining number means backlog."""
    judged = _drive_main(tmp_path, monkeypatch, ["--min-score", "0", "--limit", "1"])
    out = capsys.readouterr().out
    assert judged == [INTEL_PAIR], "the slice must take the highest-scoring eligible pair"
    assert "above_floor_remaining=1" in out, "the 1.75 pair is eligible and left over"


# ---------------------------------------------------------------------------
# clause 11 + 12: the docs match the box
# ---------------------------------------------------------------------------


def test_skill_states_the_measured_pool_limit_and_timeout():
    """clause 11.

    No skip marker on the two doc tests: they are the only thing standing between
    a reader and clauses 11/12, so a missing vault has to be a failure. A skip
    would let the contract pass by not being checked.
    """
    assert VAULT_SKILL.exists(), (
        f"{VAULT_SKILL} is absent, and clause 11 of #879 is a claim about that "
        "file — refusing to treat an unchecked claim as a pass")
    text = VAULT_SKILL.read_text(encoding="utf-8")
    # #1560 rewrote §Scheduling posture so the pool/head figures are DATED and
    # re-measurable: a literal count asserted here went red the week the figures
    # were correctly re-measured (45,228 / 658 replaced 567,123 / 5,235, and the
    # head at 658 is smaller than one slice, so no fixed pair count is the bound
    # either). What the section commits to is the mechanism, so that is what this
    # pins: a measurement carrying its date, the command that regenerates it, and
    # a bound expressed as seconds of the task window at a measured rate.
    assert re.search(r"Measured 20\d\d-\d\d-\d\d", text), (
        "the section states pool/head figures with no measurement date, so the next "
        "reader cannot tell a current figure from a stale one (#1560)")
    assert "--skip-judge" in text and "--min-score" in text, (
        "the section names no command for re-measuring the head, which is what made "
        "the old figures un-refreshable: the figure must be regenerated, not inherited")
    assert "timeout_seconds: 3000" in text
    # `\s+`, not a space: this file is prose-wrapped at ~79 columns, so a phrase
    # that is present can still be split across two lines.
    assert re.search(r"remaining\s+window\s+seconds", text), (
        "the weekly slice is not justified as a share of the task window, so a "
        "pair count is once again standing in for a time budget")
    assert "contention" in text and "~0.5" in text and "7-11" in text, (
        "throughput is not stated as contention-dependent with both measured rates "
        "(~0.5 s/pair idle, 7-11 s/pair while `primary` is saturated)")
    assert "--limit 2000" in text
    for stale in ("65K", "65k", "--limit 4000", "3600s",
                  "566,170", "5,235", "567,123", "3 weekly runs"):
        assert stale not in text, f"skill still carries {stale!r}"


def test_the_slice_recipe_rates_are_dated_in_their_own_section():
    """#4079: the date belongs where the rates are quoted, not merely somewhere.

    The node above searches the whole file, so it goes red only when NO
    `Measured 20dd-dd-dd` survives anywhere in it. That is what caught #4064's
    spill (vault dcd902193): it moved the 2026-09-26 census and the three dated
    s/pair rows into `measured-history.md`, and after it the whole-file search
    found nothing at all. But the property it removed from the body was narrower
    than the property that node checks — the slice recipe divides by ~0.5 s/pair
    idle, 1.4-2.3 at light load and 7-11 under saturation, and after the spill
    those three figures sat in §Bound the slice by seconds of the task window
    with no date beside them. A future spill that keeps one dated sentence
    elsewhere and strips the section's would keep the node above green and
    re-undate the rates, which is the rot #1560 named: "the next reader cannot
    tell a current figure from a stale one". So pin it at the section, which is
    where #4079 restored it.
    """
    assert VAULT_SKILL.exists(), (
        f"{VAULT_SKILL} is absent; #4079 is a claim about that file")
    text = VAULT_SKILL.read_text(encoding="utf-8")
    heading = "### Bound the slice by seconds of the task window"
    assert heading in text, (
        "the throughput section was renamed or moved, so the date pinned here has "
        "no home and the rates are quoted somewhere else now")
    section = re.split(r"\n#{2,3} ", text.split(heading, 1)[1], 1)[0]
    for rate in ("~0.5", "1.4-2.3", "7-11"):
        assert rate in section, (
            f"{rate} s/pair is no longer quoted in the section that carries its "
            "measurement date, so this node no longer covers it")
    assert re.search(r"Measured 20\d\d-\d\d-\d\d", section), (
        "the per-pair rates are quoted with no measurement date in their own "
        "section, so a reader cannot tell a current rate from a stale one (#4079)")


def test_the_skill_contract_tests_are_never_excluded_from_the_run():
    """#1569 clause 2: green had to come from the fix, not from stepping around it.

    These tests read `~/obsidian` directly, so they are the one place a live
    claim about the skill gets checked. They are NOT excluded by the gate's
    marker today — collected 80 equals selected 80 for this file, measured on
    #4079's base 0cf01ac9 — and that is what this pins: if a future red is
    answered by marking a node `live_vault`, the run goes green with the contract
    never read. So: no skip/xfail marker on any of these nodes, and none marked
    `live_vault`.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    for name in ("test_skill_states_the_measured_pool_limit_and_timeout",
                 "test_the_slice_recipe_rates_are_dated_in_their_own_section",
                 "test_skill_says_propose_only_and_drops_the_shrinking_pool_claim",
                 "test_skill_says_the_dated_files_are_per_date_not_per_invocation"):
        m = re.search(r"((?:@[^\n]*\n)*)def " + name, src)
        assert m, f"{name} is gone; a red test was deleted rather than fixed"
        decorators = m.group(1)
        assert "skip" not in decorators and "xfail" not in decorators \
            and "live_vault" not in decorators and "filterwarnings" not in decorators, (
            f"{name} carries a marker that would let it pass unchecked: {decorators!r}")


def test_skill_says_propose_only_and_drops_the_shrinking_pool_claim():
    """clause 12 — the skill. See the note on the test above about the skip."""
    assert VAULT_SKILL.exists(), "vault skill absent; clause 12 cannot be checked"
    text = VAULT_SKILL.read_text(encoding="utf-8")
    assert "propose-only" in text
    assert "cannot shrink" in text
    for stale in ("shrinks", "drains across weeks"):
        assert stale not in text, f"skill still claims the pool {stale!r}"


def test_skill_says_the_dated_files_are_per_date_not_per_invocation():
    """clause 4 (#3122) — the skill must forbid reading a dated file as the
    run total of one invocation.

    The fix chose append over per-invocation filenames (a timestamped name like
    `semantic-proposals-2026-10-21T175728Z.jsonl` does not match #1410's
    `semantic-proposals-????-??-??.jsonl` witness glob, which would silently
    disarm the wipe alarm), so a dated judgments/proposals file describes its
    DATE and only the printed `[summary] newly_judged=` line describes an
    invocation. Pinned as the text the next weekly run actually reads; like the
    clause 11/12 doc tests, a missing vault is a failure, not a skip.
    """
    assert VAULT_SKILL.exists(), (
        f"{VAULT_SKILL} is absent; #3122 clause 4 is a claim about that file")
    text = VAULT_SKILL.read_text(encoding="utf-8")
    assert re.search(r"every\s+judging\s+invocation\s+of\s+that\s+UTC\s+date", text), (
        "nothing in the skill says the dated judgments and proposals files carry "
        "every judging invocation of the date, so a sliced run's dated file can "
        "still be read as one invocation's total")
    assert re.search(r"row\s+count\s+is\s+an\s+upper\s+bound\s+on\s+distinct\s+pairs", text), (
        "the skill does not state that an appended dated file can repeat a pair, "
        "so its row count reads as an exact count of pairs judged")
    assert re.search(r"existence\s+check,\s*not\s+a\s+count\s+check", text), (
        "the post-run check is not labelled an existence check and nothing forbids "
        "reading the dated file's row count as the run's throughput")
    assert "`[summary] newly_judged=`" in text, (
        "the post-run check does not name the printed [summary] newly_judged= "
        "line as the per-invocation number to report")
    assert re.search(r"candidate\s+file\s+is\s+the\s+exception", text), (
        "the skill does not mark the candidate file as the one dated output that "
        "stays per-invocation, so a reader cannot tell which dated file to count")


def test_verdict_cache_comment_no_longer_claims_a_shrinking_pool():
    """clause 12 — the script's own comment above VERDICT_CACHE."""
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"(?:^#.*\n)+\s*VERDICT_CACHE", src, re.MULTILINE)
    assert m, "the comment block above VERDICT_CACHE went missing"
    block = m.group(0)
    assert "65k" not in block.lower()
    assert "shrink" not in block.lower()


# ---------------------------------------------------------------------------
# #1175 — the suffix-asymmetry merge guard
#
# A `same` verdict at merge confidence on a BARE concept paired with its ROLE-
# SUFFIXED instance (`Browser` <-> `Browser Tool`, `alfie_vr` <-> `Alfie VR
# System`) cleared every guard in `merge_allowed`, because all six existing ones
# are count/shape tests on facts, edges, numbers or possessives — none compares
# the two NAMES to each other. Measured on the 2026-09-16 run's proposals: 39 of
# 183 merge rows (21 %) have that shape with `guard_reason: null`; 6 of the 39
# carry a role noun on the short side too and are genuine aliases, so 33 are
# guardable. Reproduced on 2026-09-08 at 41 of 156 (26 %).
#
# What the guard changes is the row the human reviewer is shown: no code reads
# `action` out of the proposals file (the sweep loads it into
# `plan["semantic_proposals"]` for display, and `apply_merges` walks the sweep's
# own clusters), so the job here is to hand that reviewer `alias_only` with a
# reason instead of an unguarded `merge`.
# ---------------------------------------------------------------------------

# The three bare↔role-suffixed pairs #1175 names off the live proposals.
BARE_SUFFIXED = [
    ("Browser", "Browser Tool"),
    ("alfie_vr", "Alfie VR System"),
    ("OpenClaw Cron", "OpenClaw Cron System"),
]

# Genuine aliases from the same proposals file whose SHORT side also carries a
# role noun — the six the item's own exclusion rule removes from the 39, and the
# reason the guard must not fire when both names carry a suffix.
BOTH_SUFFICED = [
    ("Claude SDK Hooks", "Claude Agent SDK Hooks"),
    ("Tool MCP", "Tool MCP Service"),
    ("Autonomy System", "Autonomy Task System"),
    ("agent_mcp", "agent-tool-mcp"),
    ("Current System", "Current Agent System"),
    ("Claude SDK TypeScript", "Claude Agent SDK (TypeScript)"),
]

# The six reasons `merge_allowed` returned before #1175, plus the one its caller
# supplies itself when confidence lands between the two thresholds. Clause 3
# allows any of these for a both-suffixed pair; only `suffix_asymmetry` is
# forbidden.
PRE_EXISTING_GUARD_REASONS = {
    "task_number_in_name", "timestamp_id_in_name", "possessive_artifact",
    "combined_facts_over_cap", "variant_too_many_facts", "variant_too_many_edges",
    "below_merge_threshold",
}


def test_suffix_asymmetry_downgrades_bare_vs_role_suffixed_pairs():
    """clause 1 — the pairs #1175 names come back guard-reasoned, not merged."""
    for a, b in BARE_SUFFIXED:
        assert ser.merge_allowed(a, b, {}) == (False, "suffix_asymmetry"), (a, b)


def test_suffix_asymmetry_is_direction_independent():
    """clause 2 — the downgrade cannot depend on which name is listed first."""
    for a, b in BARE_SUFFIXED:
        assert ser.merge_allowed(b, a, {}) == (False, "suffix_asymmetry"), (b, a)


def test_suffix_asymmetry_spares_pairs_whose_short_side_is_suffixed_too():
    """clause 3 — those six are real aliases; the guard must leave them alone."""
    for a, b in BOTH_SUFFICED:
        for pair in ((a, b), (b, a)):
            allowed, reason = ser.merge_allowed(pair[0], pair[1], {})
            assert reason != "suffix_asymmetry", pair
            assert allowed or reason in PRE_EXISTING_GUARD_REASONS, (pair, reason)


def test_suffix_asymmetry_spares_a_non_role_remainder_and_an_identical_pair():
    """clause 4 — nothing outside the role list may trigger a downgrade."""
    for a, b in [("Voice Mode", "Voice Mode Alpha"),     # the clause's own example
                 ("Knowledge", "Knowledge Library"),     # this script's own good duplicate
                 ("RAG", "RAG Notes")]:
        for pair in ((a, b), (b, a)):
            assert ser.merge_allowed(pair[0], pair[1], {})[1] != "suffix_asymmetry", pair
    # Names that normalize to the same thing are not a proper containment.
    for a, b in [("Browser Tool", "browser-tool"), ("Browser", "Browser")]:
        assert ser.is_suffix_asymmetric(a, b) is False, (a, b)
        assert ser.merge_allowed(a, b, {})[1] != "suffix_asymmetry", (a, b)


def test_role_noun_list_is_the_one_the_item_names():
    """clause 1 — the guard's vocabulary, pinned rather than implied.

    Containment is only as tight as this set: widened and ordinary pairs start
    coming back alias-only, narrowed and `Browser`/`Browser Tool` ships as a
    destructive merge candidate.
    """
    assert ser.MERGE_ROLE_TOKENS == {
        "system", "service", "agent", "sdk", "pipeline", "task", "loop", "app",
        "tool", "toolkit", "framework", "module", "component", "version",
    }


def test_name_tokens_keeps_the_role_words_that_tokenize_drops():
    """The guard reads the words `tokenize` throws away, so it has its own.

    `system`/`tool`/`task` are in `NAME_STOPWORDS` for Jaccard, so reusing
    `tokenize` here would make `Browser` and `Browser Tool` tokenize identically
    and the guard could never see the suffix — a green test either way.
    """
    assert ser.name_tokens("Browser Tool") == {"browser", "tool"}
    assert "tool" not in ser.tokenize("Browser Tool"), "Jaccard still drops role words"


# Pairs for the whole-run seam test. `Browser`/`Browser Tool` is the guardable
# shape; `Tool MCP`/`Tool MCP Service` is the both-suffixed control that must
# survive as a merge candidate. Both score exactly 4.0 — jaccard 1.0 × 3 once
# the role words drop out of `tokenize`, plus 1.0 for a shared 5-char stem — so
# the default `--min-score 4.0` floor lets the run judge them, and disjoint
# neighbor sets hold `shared_neighbors` at 0.
GUARD_RUN_ENTITIES = ["Browser", "Browser Tool", "Tool MCP", "Tool MCP Service"]
GUARD_RUN_NEIGHBORS = {
    "Browser": {"nb1"}, "Browser Tool": {"nb2"},
    "Tool MCP": {"nb3"}, "Tool MCP Service": {"nb4"},
}


def test_run_downgrades_the_bare_suffix_pair_before_the_sweep_sees_it(
        tmp_path, monkeypatch, capsys):
    """The seam #1175 is about: main() → proposals file → the sweep's real loader.

    No code consumes the proposals' `action` field except a person reading the
    sweep's plan, which is precisely why the guard belongs in `merge_allowed`
    and not in the emitter — so this asserts on the row the sweep is handed.
    """
    judged = _drive_main(tmp_path, monkeypatch, [], confidence=0.93,
                         entities=GUARD_RUN_ENTITIES, neighbors=GUARD_RUN_NEIGHBORS)
    out = capsys.readouterr().out
    assert len(judged) == 2, judged
    assert "suffix_asymmetry" in out, f"guard missing from the run report: {out}"

    run_log = tmp_path / "semantic-proposals-2099-01-01.jsonl"
    rows = {(r["canonical"], r["variant"]): r
            for r in (json.loads(l) for l in run_log.read_text().splitlines() if l.strip())}
    guardable = rows[("Browser", "Browser Tool")]
    assert guardable["action"] == "alias_only", guardable
    assert guardable["guard_reason"] == "suffix_asymmetry", guardable

    control = rows[("Tool MCP", "Tool MCP Service")]
    assert control["action"] == "merge", control
    assert control["guard_reason"] is None, control

    # And the sweep, through its own loader, is shown the downgrade.
    by_pair = {(p["canonical"], p["variant"]): p
               for p in sweep.load_semantic_proposals(tmp_path)}
    assert by_pair[("Browser", "Browser Tool")]["action"] == "alias_only"
    assert by_pair[("Tool MCP", "Tool MCP Service")]["action"] == "merge"


# ── #1176: dated output files carry the UTC date ─────────────────────────────


def _zone_disagreeing_with_utc() -> str:
    """Etc/GMT+12 is UTC-12 and Etc/GMT-14 is UTC+14, so at any instant at
    least one of them sits on a different calendar date from UTC."""
    import os
    import time as _time
    utc_date = _time.strftime("%Y-%m-%d", _time.gmtime())
    for zone in ("Etc/GMT+12", "Etc/GMT-14"):
        out = subprocess.run(
            [sys.executable, "-c", "import time; print(time.strftime('%Y-%m-%d'))"],
            env={**os.environ, "TZ": zone}, capture_output=True, text=True, check=True,
        ).stdout.strip()
        if out != utc_date:
            return zone
    raise AssertionError("neither zone disagrees with UTC — tzdata missing?")


def test_dated_paths_use_the_utc_date_under_a_disagreeing_tz():
    import os
    zone = _zone_disagreeing_with_utc()
    code = (
        "import importlib.util, json, sys, datetime\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('ser_tz', {str(SCRIPT)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps({'utc': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d'),\n"
        "  'local': datetime.datetime.now().strftime('%Y-%m-%d'),\n"
        "  'names': [m.CANDIDATE_LOG.name, m.JUDGMENT_LOG.name, m.PROPOSAL_LOG.name]}))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], env={**os.environ, "TZ": zone},
                         capture_output=True, text=True, cwd=str(ROOT))
    assert res.returncode == 0, res.stderr
    got = json.loads(res.stdout.strip().splitlines()[-1])
    assert got["local"] != got["utc"], f"{zone} did not disagree with UTC: {got}"
    for name in got["names"]:
        assert name.endswith(f"-{got['utc']}.jsonl"), (zone, got)


def test_no_dated_path_is_built_from_a_naive_now():
    naive = [
        (i, line) for i, line in enumerate(SCRIPT.read_text().splitlines(), 1)
        if "datetime.now()" in line
    ]
    assert naive == [], f"naive datetime.now() in the script: {naive}"


# ---------------------------------------------------------------------------
# #745: `_definition` must not grow sys.path, and must still reach the gate
# ---------------------------------------------------------------------------


def _memory_entries(path=None):
    return [p for p in (path if path is not None else sys.path)
            if p.rstrip("/").endswith("scripts/memory")]


def test_definition_leaves_sys_path_alone(monkeypatch, tmp_path):
    """50 calls: len(sys.path) unchanged and no new scripts/memory entry.

    The insert used to live inside the function — one duplicate per call —
    so the module-level guard is what this pins. The first call is made
    before the snapshot because it pays the one-time lazy import of
    entity_semantic_gate, whose own module-level insert is that file's
    business, not per-call growth here."""
    monkeypatch.setattr(ser, "FACTS_ROOT", tmp_path)
    ser._definition("warm the lazy import")
    before = list(sys.path)
    for _ in range(50):
        ser._definition("anything")
    assert len(sys.path) == len(before), (len(before), len(sys.path))
    assert _memory_entries() == _memory_entries(before)


def _fabricate_entity(root: Path, entity: str) -> str:
    definition = "A fabricated entity that exists only in this test."
    d = root / entity
    d.mkdir()
    (d / f"{entity}-overview.md").write_text(
        f"---\ndefinition: {definition}\n---\n"
        "# Summary\n\nProse paragraph long enough to be a fallback line if the field is missed.\n",
        encoding="utf-8",
    )
    # A sibling fact file the fallback would concatenate first (sorted order).
    (d / f"{entity}-facts.md").write_text("- some fact about it\n", encoding="utf-8")
    return definition


def test_script_adds_scripts_memory_to_sys_path_at_most_once(tmp_path):
    """Fresh interpreter, only the script loaded: after 50 calls exactly one
    scripts/memory entry, and the gate still answers. The in-process tests
    cannot say either — entity-resolution-sweep.py, which this module also
    loads, puts scripts/memory on the path itself and would mask a deleted
    insert — so both clauses are checked where nothing else is on the path."""
    definition = _fabricate_entity(tmp_path, "Fabricated Thing")
    code = (
        "import importlib.util, json, sys, pathlib\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"spec = importlib.util.spec_from_file_location('ser_fresh', {str(SCRIPT)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        f"m.FACTS_ROOT = pathlib.Path({str(tmp_path)!r})\n"
        "m._definition('warm')\n"
        "before = len(sys.path)\n"
        "for _ in range(50): m._definition('anything')\n"
        "mem = [p for p in sys.path if p.rstrip('/').endswith('scripts/memory')]\n"
        "print(json.dumps({'before': before, 'after': len(sys.path), 'memory': mem,\n"
        "  'definition': m._definition('Fabricated Thing')}))\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=str(ROOT))
    assert res.returncode == 0, res.stderr
    got = json.loads(res.stdout.strip().splitlines()[-1])
    assert got["before"] == got["after"], got
    assert got["memory"] == [str(MEMORY)], got
    assert got["definition"] == definition, got


def test_definition_resolves_through_the_gate_not_the_fallback(monkeypatch, tmp_path):
    """The sibling-dir import has to keep resolving with the per-call insert
    gone: `except Exception` would otherwise hand back load_fact_snippets for
    every pair and nothing downstream would notice."""
    entity = "Fabricated Thing"
    definition = _fabricate_entity(tmp_path, entity)
    monkeypatch.setattr(ser, "FACTS_ROOT", tmp_path)
    got = ser._definition(entity)
    assert got == definition
    assert got != ser.load_fact_snippets(entity, 300)


# #746: the verdict cache gives space back — newest row per pair, never by key
# ---------------------------------------------------------------------------


def _verdict(a, b, key, judged_at, verdict="distinct"):
    return {"key": key, "a": a, "b": b, "judged_at": judged_at,
            "verdict": verdict, "confidence": 0.9, "reason": "r"}


def _write_rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_compaction_keeps_the_newest_row_per_pair_and_backs_up_first(tmp_path):
    """Two rows for one pair under two keys (the pair re-judged after a
    definition rewrite, the second time with the names reversed) plus one
    singleton: the older row is dropped, both pairs stay loadable, and the
    original file is beside it as a `.bak` before anything was rewritten."""
    cache = tmp_path / "semantic-verdicts-pairs.jsonl"
    rows = [_verdict("Claude", "Claude Code", "k-old", "2026-09-09T01:00:00+00:00", "same"),
            _verdict("qwen3-tts", "Qwen3 TTS", "k-single", "2026-09-09T01:01:00+00:00"),
            _verdict("Claude Code", "Claude", "k-new", "2026-09-16T01:00:00+00:00", "related")]
    _write_rows(cache, rows)

    out = ser.compact_verdict_cache(cache, keep=5)

    assert (out["kept"], out["dropped"]) == (2, 1), out
    loaded = ser.load_verdict_cache(cache)
    assert set(loaded) == {"k-single", "k-new"}, "the newest row per pair survives"
    assert loaded["k-new"]["verdict"] == "related"
    baks = list(tmp_path.glob("semantic-verdicts-pairs.jsonl*.bak"))
    assert [out["backup"]] == baks
    assert [json.loads(l) for l in baks[0].read_text().splitlines()] == rows, \
        "the backup is the file as it was before the rewrite"
    # Kept rows keep their order, so a later compaction still reads file order
    # as judgment order.
    assert [json.loads(l)["key"] for l in cache.read_text().splitlines()] == ["k-single", "k-new"]


def test_compaction_never_recomputes_a_key(tmp_path, monkeypatch):
    """#728 is open: a key hashes rewritten prose, so a row's key going stale is
    not evidence its verdict is dead. Compaction must not consult the
    definitions at all — pinned by making that consultation raise."""
    cache = tmp_path / "semantic-verdicts-pairs.jsonl"
    _write_rows(cache, [_verdict("a", "b", "k1", "2026-09-09T00:00:00+00:00"),
                        _verdict("a", "b", "k2", "2026-09-10T00:00:00+00:00"),
                        _verdict("c", "d", "k3", "2026-09-10T00:00:00+00:00")])

    def _boom(*_a, **_k):
        raise AssertionError("compaction consulted a definition")

    monkeypatch.setattr(ser, "_definition", _boom)
    monkeypatch.setattr(ser, "_cache_key", _boom)
    out = ser.compact_verdict_cache(cache)
    assert (out["kept"], out["dropped"]) == (2, 1)
    assert set(ser.load_verdict_cache(cache)) == {"k2", "k3"}


def test_a_compaction_with_nothing_to_drop_rewrites_nothing(tmp_path):
    cache = tmp_path / "semantic-verdicts-pairs.jsonl"
    _write_rows(cache, [_verdict("a", "b", "k1", "2026-09-09T00:00:00+00:00")])
    before = cache.stat().st_mtime_ns
    out = ser.compact_verdict_cache(cache)
    assert out == {"kept": 1, "dropped": 0, "backup": None}
    assert cache.stat().st_mtime_ns == before
    assert list(tmp_path.glob("*.bak")) == []
    assert ser.compact_verdict_cache(tmp_path / "absent.jsonl") == {
        "kept": 0, "dropped": 0, "backup": None}


def test_compaction_backups_are_pruned_to_keep(tmp_path, monkeypatch):
    """The sweep's `.bak` discipline: 246 files in 8 days is how backups used
    to accumulate there, so a weekly compaction must not restart that."""
    cache = tmp_path / "semantic-verdicts-pairs.jsonl"
    stamps = iter(range(100))
    real_datetime = ser.datetime

    class _Clock:
        """Distinct second per call, so seven backups get seven names."""
        @staticmethod
        def now(_tz=None):
            return real_datetime(2026, 9, 1, 0, 0, next(stamps), tzinfo=ser.timezone.utc)

    monkeypatch.setattr(ser, "datetime", _Clock)
    for i in range(7):
        ser.append_verdict(_verdict("a", "b", f"k{i}", f"2026-09-0{i + 1}T00:00:00+00:00"), cache)
        ser.append_verdict(_verdict("a", "b", f"k{i}x", f"2026-09-0{i + 1}T01:00:00+00:00"), cache)
        out = ser.compact_verdict_cache(cache, keep=3)
        assert out["dropped"] >= 1
    assert len(list(tmp_path.glob("semantic-verdicts-pairs.jsonl*.bak"))) == 3


def test_summary_line_carries_the_compaction():
    line = ser.run_summary(newly_judged=5, from_cache=1, above_floor_total=10,
                           selected=6, min_score=4.0,
                           compact={"kept": 40, "dropped": 3, "backup": None})
    assert "compact: kept 40 dropped 3" in line
    assert line.count("\n") == 0
    assert "compact" not in ser.run_summary(1, 0, None, 1, 4.0), \
        "a replay judges nothing and reports no compaction"


# ---------------------------------------------------------------------------
# #1894 — review-only name-shape flags: base-vs-release and bare-vs-expanded
# ---------------------------------------------------------------------------

# Clause 1's own list, in the order the item gives it, plus the roman-numeral
# coda the acceptance names. `Megatron`/`Megatron-LM` is here as a TRUE case
# because a flag is not a downgrade: #1175 forbids firing the guard on it, and
# this class is exactly the one a reviewer should see the word about.
VERSION_CODA_PAIRS = [
    ("Mythos", "Mythos 5"),
    ("Mamba", "Mamba-1"),
    ("Parakeet", "Parakeet v3"),
    ("PRISM", "PRISM-VL"),
    ("ISO 13849", "ISO 13849-1"),
    ("BrowseComp", "BrowseComp+"),          # invisible to `name_tokens`
    ("RobotArena", "RobotArena∞"),          # ditto
    ("Cosmos Reason", "Cosmos Reason II"),
]

# Must stay unflagged. The first two are clause 1's own False cases and each is
# a different failure mode: `alpha` is a stage word riding on a project's own
# name, and `Knowledge Library` is this file's known-good duplicate. The rest
# are the pairs whose token sets are equal or whose separator is not a version
# marker — the shapes a naive `extra token exists` rule would catch by accident.
NOT_VERSION_CODA = [
    ("Voice Mode", "Voice Mode Alpha"),
    ("Knowledge", "Knowledge Library"),
    ("Browser", "Browser"),
    ("Mythos", "Mythos"),
    ("alfie_vr", "Alfie VR System"),
    ("Browser Tool", "browser-tool"),
    # The #1175 row, so the version predicate and `merge_allowed` agree on it: the
    # leftover `version` is a ROLE noun, which is the class that guard owns. It is
    # also the only role token that is not simultaneously a stopword, so deleting
    # the role-token exclusion would be invisible on every other pair here — this
    # is the one that makes that branch falsifiable.
    ("Browser", "Browser Version"),
    # #4568: a man-page section is a place in the manual, not a release. The six
    # pairs the shipped predicate fired on (three of them live merge rows in the
    # 2026-11-25 proposals); `name_tokens` hands the section over as a bare number.
    ("fanotify", "fanotify(7)"),
    ("auditctl(8)", "auditctl"),
    ("inotify", "inotify(7)"),
    ("capabilities", "capabilities(7)"),
    ("fanotify_init", "fanotify_init(2)"),
    ("fapolicyd.rules", "fapolicyd.rules(5)"),
]


def test_version_suffix_predicate_fires_only_on_release_codas():
    """clause 1 — one name is the other plus a release token, and nothing else.

    Asserted in both orientations: a proposal lists canonical first only after
    `pick_canonical` runs, and the flag is computed on the judged pair.
    """
    for a, b in VERSION_CODA_PAIRS:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is True, pair
    for a, b in NOT_VERSION_CODA:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is False, pair
    # The symbol codas need the raw text: with the token sets equal, a rule
    # built on `name_tokens` containment cannot see `+` or `∞` at all. This is
    # the witness that the True results above are not coming from tokens.
    assert ser.name_tokens("BrowseComp+") == ser.name_tokens("BrowseComp")
    assert ser.has_release_symbol("BrowseComp+") and not ser.has_release_symbol("BrowseComp")
    # And a release token is not merely "a leftover token that is not a word".
    assert ser.is_release_token("5") and ser.is_release_token("v3") and ser.is_release_token("vl")
    assert not ser.is_release_token("alpha") and not ser.is_release_token("library")


# ---------------------------------------------------------------------------
# #4269 — the third shape: BOTH names carry a release token and the two disagree
#
# The two original shapes both compare whole token SETS, so a pair whose names
# each spell a version is invisible to them: neither set contains the other and
# the sets are not equal. The live rows are in the 2026-11-19 proposals —
# `DeepSeek-V4-Flash` <-> `DeepSeek 4.1 Flash` (`same`, c=0.95, `action: merge`,
# `review_flag: null`) and `GR00T N1.7` <-> `GR00T 1.7` — and each row's own
# reason concedes the difference it is being asked to erase ("minor version
# naming variations (4.1 vs 4)").
# ---------------------------------------------------------------------------

VERSION_CONFLICT_PAIRS = [
    ("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash"),   # {v4} vs {4, 1}
    ("GR00T N1.7", "GR00T 1.7"),                   # {7} vs {1, 7}
    ("Cosmos Reason 1", "Cosmos Reason 2"),        # {1} vs {2}: two releases
]

# A version number on ONE side and an ordinary word on the other: nothing
# disagrees, so this shape must stay shut. `GR00T 2` / `GR00T N2` is a real
# 2026-11-19 row whose `nN` spelling is not a release token, and the other two
# are the same shape in prose. Drop the both-sides precondition to a bare set
# comparison and every row here fires — which is why they are here and
# `NOT_VERSION_CODA` cannot stand in for them: on those thirteen pairs both release
# sets are EMPTY, so an empty-vs-empty comparison agrees whether or not the
# precondition is enforced.
ONE_SIDED_VERSION = [
    ("Mythos 5", "Mythos Five"),
    ("Sonnet 4", "Claude Sonnet"),
    ("GR00T 2", "GR00T N2"),
]


def test_a_version_disagreement_on_both_names_is_flagged():
    """clause 1 (#4269) — both names carry a release token and they disagree.

    Asserted in both orientations, as every other name-shape node does. The
    row the item names came out of the 2026-11-19 run as a `merge` at c=0.95
    with `review_flag: null`, and `name_shape_review_flag` is the only caller
    of this predicate, so the flag's word is the assertion that matters.
    """
    for a, b in VERSION_CONFLICT_PAIRS:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is True, pair
            assert ser.name_shape_review_flag(*pair) == ser.REVIEW_FLAG_VERSION_SUFFIX, pair
    # The dot is a separator, not part of a token: the comparison is {4} against
    # {4, 1}, never the string `4.1` against `v4`.
    assert ser.name_tokens("DeepSeek 4.1 Flash") == {"deepseek", "4", "1", "flash"}
    assert ser.release_tokens("DeepSeek-V4-Flash") == {"4"}
    assert ser.release_tokens("DeepSeek 4.1 Flash") == {"4", "1"}


def test_the_same_release_spelled_two_ways_is_not_a_version_disagreement():
    """clause 2 (#4269) — `v3` and `3` are one release, so they cannot disagree.

    `Depth Anything 3` / `Depth Anything V3` is a `merge` row in the committed
    witness with `review_flag: null`, and it is the pair that settles how the
    comparison is done: `is_release_token` accepts both spellings and `3` != `v3`,
    so comparing the tokens RAW labels that row a version conflict and moves the
    witness's eleven flagged merges to twelve. The reduction is therefore the
    clause, not a refinement of it.
    """
    for pair in (("Depth Anything 3", "Depth Anything V3"),
                 ("Depth Anything V3", "Depth Anything 3")):
        assert ser.is_version_suffix_asymmetry(*pair) is False, pair
        assert ser.name_shape_review_flag(*pair) is None, pair
    # The two facts that make the raw comparison over-fire, pinned so the
    # reduction inside `is_version_suffix_asymmetry` cannot be dropped as redundant.
    assert ser.is_release_token("3") and ser.is_release_token("v3") and "3" != "v3"
    assert ser.release_tokens("Depth Anything V3") == ser.release_tokens("Depth Anything 3") == {"3"}
    # Only a `v` glued to digits reduces. The roman numeral `v` IS a release token
    # and is not the number five: reducing it would fold `Cosmos Reason V` into
    # `Cosmos Reason 5`, which is the same conflation this shape exists to name.
    assert ser.release_tokens("Cosmos Reason V") == {"v"}
    assert ser.release_tokens("Cosmos Reason II") == {"ii"}


def test_the_version_disagreement_needs_a_release_token_on_both_names():
    """clause 3 (#4269) — one number and one ordinary word is a naming difference.

    `NOT_VERSION_CODA` is the thirteen pairs that must stay unlabelled, restated here
    because this shape is the one that could newly reach them: `alpha`, `library`
    and `version` are stage and role words, `vr` and `tool` are not version shapes,
    and an identical pair has ONE set rather than two that disagree.
    """
    for a, b in NOT_VERSION_CODA:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is False, pair
    for a, b in ONE_SIDED_VERSION:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is False, pair
            assert ser.name_shape_review_flag(*pair) is None, pair
    # The precondition is measured, not merely implied by the answers above.
    assert ser.release_tokens("Voice Mode Alpha") == set()
    assert ser.release_tokens("Browser Version") == set()
    assert ser.release_tokens("Mythos 5") == {"5"} and ser.release_tokens("Mythos Five") == set()


def test_a_version_disagreement_is_labelled_and_still_merged(monkeypatch):
    """clause 4 (#4269) — the new shape labels; it does not decide.

    #1894 clause 3, restated in `name_shape_review_flag`'s docstring, forbids any
    caller treating a non-None answer as a reason to withhold a merge, so both
    answers have to appear on the SAME pair in the same breath. Facts are stubbed
    to TWO each, as in `test_review_flags_never_change_what_merge_allowed_returns`:
    inside `MERGE_VARIANT_MAX_FACTS`, so `(True, "ok")` is a statement about the
    flag and not about an empty store.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: 2)
    for pair in (("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash"),
                 ("DeepSeek 4.1 Flash", "DeepSeek-V4-Flash")):
        assert ser.name_shape_review_flag(*pair) == ser.REVIEW_FLAG_VERSION_SUFFIX, pair
        assert ser.merge_allowed(*pair, {}) == (True, "ok"), pair
    # No seventh guard was added, and the #1175 guard still answers only on its
    # own containment class: these two names neither contain nor equal one another.
    assert ser.is_suffix_asymmetric("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash") is False
    assert ser.merge_allowed("Browser", "Browser Tool", {}) == (False, "suffix_asymmetry")


def test_the_version_disagreement_survives_the_emitter_onto_the_sweep_row(tmp_path, monkeypatch,
                                                                          capsys):
    """The seam #4269 is actually about: #67 proposes in one process, the sweep reads
    the JSONL in another.

    A predicate that fires only in-process changes nothing, so this drives the real
    `main()` over the item's own pair with `--replay` — no engine, the same path a
    reviewer re-checking a week's proposals takes — and reads the dated file back.
    `GR00T 2` / `GR00T N2` rides along as the control: same base name, a version on
    one side only, and it must still reach the sweep unlabelled.
    """
    judgments = tmp_path / "semantic-verdicts-pairs-2099-01-01.jsonl"
    judgments.write_text("".join(json.dumps({
        "a": a, "b": b, "verdict": "same", "confidence": 0.95, "reason": "replayed",
    }) + "\n" for a, b in [("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash"),
                            ("GR00T 2", "GR00T N2")]))

    _drive_main(tmp_path, monkeypatch,
                ["--replay", str(judgments), "--min-score", "4.0"],
                entities=["DeepSeek-V4-Flash", "DeepSeek 4.1 Flash", "GR00T 2", "GR00T N2"],
                neighbors={})
    out = capsys.readouterr().out

    rows = {(frozenset((r["canonical"], r["variant"]))): r
            for r in _row_lines(tmp_path / "semantic-proposals-2099-01-01.jsonl").values()}
    conflict = frozenset({"DeepSeek-V4-Flash", "DeepSeek 4.1 Flash"})
    assert rows[conflict]["review_flag"] == "version_suffix_mismatch", rows[conflict]
    assert rows[conflict]["action"] == "merge", (
        f"the flag must not have downgraded the row: {rows[conflict]}")
    assert rows[frozenset({"GR00T 2", "GR00T N2"})]["review_flag"] is None, rows
    assert _review_flag_counts(out) == {"version_suffix_mismatch": 1}, out


def test_the_new_shape_adds_no_row_to_the_committed_witness():
    """clause 5 (#4269) — the flag's audit baseline is still eleven rows, not twelve.

    Re-derives over the same committed bytes as
    `test_the_quoted_run_counts_re_derive_from_the_committed_witness`, which is where
    the eleven come from, and pins the one row this shape could have added:
    `Depth Anything 3` <-> `Depth Anything V3` is a `merge` row IN that file, so a
    raw release-token comparison takes this count to twelve and the reduction is the
    only thing keeping the baseline readable. The target pair is not in the file at
    all, so nothing here is a restatement of a flag that already fired.
    """
    assert WITNESS_ARTIFACT.exists(), (
        f"{WITNESS_ARTIFACT} is clause 6's witness and is not on disk")
    rows = [json.loads(l) for l in WITNESS_ARTIFACT.read_text().splitlines() if l.strip()]
    merge_rows = [r for r in rows if r.get("action") == "merge"]
    assert len(merge_rows) == 48, f"48 merge-action rows expected, got {len(merge_rows)}"

    pairs = {(r["canonical"], r["variant"]) for r in merge_rows}
    flagged = {p for p in pairs
               if ser.name_shape_review_flag(*p) == ser.REVIEW_FLAG_VERSION_SUFFIX}
    assert len(flagged) == 11, sorted(flagged)
    assert ("Depth Anything 3", "Depth Anything V3") in pairs
    assert ("Depth Anything 3", "Depth Anything V3") not in flagged, sorted(flagged)
    assert not ({("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash"),
                 ("GR00T N1.7", "GR00T 1.7")} & pairs)


def test_bare_name_expansion_flags_a_one_token_name_and_not_two_full_names():
    """clause 2 — `Jason` vs `Jason Ma` is a name-identity question, this is not one."""
    for pair in (("Jason", "Jason Ma"), ("Jason Ma", "Jason")):
        assert ser.name_shape_review_flag(*pair) == ser.REVIEW_FLAG_BARE_NAME, pair
    # Two distinct full names: no containment, so nothing fires.
    for pair in (("Jason Ma", "Kim Ma"), ("Kim Ma", "Jason Ma")):
        assert ser.name_shape_review_flag(*pair) is None, pair
    # The classes the predicate declines on purpose, each for its own stated
    # reason: #1175 owns a role-noun remainder, the version word is more
    # specific than the name-shape one, and role→product is declined by the
    # ruling on #1894 (13 of 15 such rows are one referent), so it stays unflagged.
    # `Tool MCP` / `Tool MCP Service` is #1175's own row from the run report, and it
    # is the witness that the role-noun exclusion is read at all: `tool` happens to
    # sit in `NAME_STOPWORDS` as well, so `Browser`/`Browser Tool` alone would stay
    # green with `MERGE_ROLE_TOKENS` deleted from the predicate — and the two classes
    # would share a row whose label changes whenever #1175's list grows.
    for pair in (("Browser", "Browser Tool"), ("Tool MCP", "Tool MCP Service")):
        assert ser.name_shape_review_flag(*pair) is None, pair
    assert ser.name_shape_review_flag("Parakeet", "Parakeet v3") == ser.REVIEW_FLAG_VERSION_SUFFIX
    assert ser.name_shape_review_flag("orchestrator", "Orchestrator AI") is None
    assert ser.name_shape_review_flag("On-device", "On-Device AI") is None
    # The honest cost of having no surname dictionary on this box, pinned so a
    # widening of the class cannot hide it: a bare common noun vs its compound
    # is flagged too. A flag can pay for that; a guard could not.
    assert ser.name_shape_review_flag("Knowledge", "Knowledge Library") == ser.REVIEW_FLAG_BARE_NAME


def test_the_no_widen_ruling_is_recorded_and_nothing_still_calls_it_open():
    """#1991: three sites went on deferring the role→product question after the
    owed-check ruling on #1894 declined to widen the flag class."""
    source = SCRIPT.read_text(encoding="utf-8")
    head, _, _ = source.partition("NAME_EXPANSION_PRODUCT_SUFFIXES = {")
    block = head[head.rindex("# The role→product class"):]
    assert "#1894" in block and "Declined" in block
    assert "must not make for " + "a human" not in block
    doc = " ".join(ser.is_bare_name_expansion.__doc__.split())
    assert "declined under #1894's ruling" in doc
    assert "has not been " + "answered" not in doc
    still_open = re.compile("has not been " + "answered|has not been " + "given|"
                            "must not make for " + "a human|owed " + "entry 2")
    for path in (SCRIPT, Path(__file__)):
        hits = [ln for ln in path.read_text(encoding="utf-8").splitlines() if still_open.search(ln)]
        assert hits == [], (path.name, hits)
    # No behaviour moved with the prose.
    for pair in (("orchestrator", "Orchestrator AI"), ("On-device", "On-Device AI")):
        assert ser.name_shape_review_flag(*pair) is None, pair
        assert ser.merge_allowed(*pair, {}) == (True, "ok"), pair


def test_review_flags_never_change_what_merge_allowed_returns(monkeypatch):
    """clause 3 — labelling is not deciding: no flagged pair loses its merge.

    Facts are monkeypatched to TWO per entity, not zero: still inside what the
    guards permit (`MERGE_VARIANT_MAX_FACTS` is 3, the combined cap 25), so the
    mass rules below the name rules actually run over these pairs instead of
    passing on an empty store — `(True, "ok")` from a zero-facts stub would be
    true no matter what the flag did. The node's own witness is the last block:
    raise those same facts past the cap and the guard DOES downgrade, which is
    what makes every `(True, "ok")` above a statement about the flag rather than
    about an empty store.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: 2)
    for a, b in VERSION_CODA_PAIRS + [("Jason", "Jason Ma"), ("Jason Ma", "Kim Ma")]:
        for pair in ((a, b), (b, a)):
            assert ser.merge_allowed(*pair, {}) == (True, "ok"), pair

    # #1175 clause 4, unchanged: a non-role remainder and an identical pair keep
    # not firing `suffix_asymmetry`, and the role-noun class still does.
    for a, b in [("Voice Mode", "Voice Mode Alpha"), ("Knowledge", "Knowledge Library"),
                 ("RAG", "RAG Notes"), ("Browser Tool", "browser-tool"), ("Browser", "Browser")]:
        for pair in ((a, b), (b, a)):
            assert ser.merge_allowed(*pair, {})[1] != "suffix_asymmetry", pair
    assert ser.merge_allowed("Browser", "Browser Tool", {}) == (False, "suffix_asymmetry")

    # The witness: with the store read raised past the variant cap, a flagged
    # pair is downgraded by the GUARD, not by the label — so the passes above
    # were the guards deciding, and this module cannot go green by feeding
    # `merge_allowed` nothing to decide about.
    monkeypatch.setattr(ser, "count_facts", lambda e: ser.MERGE_VARIANT_MAX_FACTS + 2)
    assert ser.merge_allowed("Mythos", "Mythos 5", {}) == (False, "variant_too_many_facts")


# Pairs for the whole-run seam. All three score above `--min-score 2.0` (each
# pair is a 5-char stem share plus a 0.5 Jaccard = 2.5, except the control's
# stopword-dropped 1.0 Jaccard = 4.0), and every neighbour set is disjoint so
# `shared_neighbors` stays 0 and the pool is exactly these three pairs.
FLAG_RUN_ENTITIES = ["Mythos", "Mythos 5", "Jason", "Jason Ma", "Tool MCP", "Tool MCP Service"]
FLAG_RUN_NEIGHBORS = {name: {f"nb-{i}"} for i, name in enumerate(FLAG_RUN_ENTITIES)}
FLAG_RUN_ARGV = ["--min-score", "2.0"]


def _flag_run(tmp_path, monkeypatch, capsys):
    """One run with a version pair, a bare-name pair and an unflagged control."""
    _drive_main(tmp_path, monkeypatch, FLAG_RUN_ARGV,
                entities=FLAG_RUN_ENTITIES, neighbors=FLAG_RUN_NEIGHBORS)
    return capsys.readouterr().out


def _row_lines(path: Path) -> dict:
    return {(r["canonical"], r["variant"]): r
            for r in (json.loads(line) for line in path.read_text().splitlines() if line.strip())}


def test_run_writes_the_review_flag_onto_the_row_the_sweep_reads(tmp_path, monkeypatch, capsys):
    """clause 4 — the flag survives the emitter, the JSONL and the sweep's loader.

    Two processes meet only through `semantic-proposals-latest.jsonl`: #67
    proposes weekly, the sweep reads every 15 minutes. So this drives the real
    `main()`, reads the dated file back, and then asks the sweep's own surfacer
    what it would put in `plan["semantic_proposals"]` — the list that line
    assigns verbatim.
    """
    _flag_run(tmp_path, monkeypatch, capsys)

    run_rows = _row_lines(tmp_path / "semantic-proposals-2099-01-01.jsonl")
    assert (run_rows[("Mythos", "Mythos 5")]["review_flag"] == "version_suffix_mismatch"
            and run_rows[("Jason", "Jason Ma")]["review_flag"] == "bare_name_expansion"), run_rows
    control = run_rows[("Tool MCP", "Tool MCP Service")]
    assert control["review_flag"] is None, control
    # Labelling only, at the run level too: a flagged row keeps the merge it
    # earned, and the control's fields are untouched by the new key.
    assert {k: run_rows[k]["action"] for k in run_rows} == {k: "merge" for k in run_rows}
    assert control["guard_reason"] is None, control

    swept = {(p["canonical"], p["variant"]): p
             for p in sweep.load_semantic_proposals(tmp_path)}
    assert swept[("Mythos", "Mythos 5")]["review_flag"] == "version_suffix_mismatch", swept
    surfaced, _never = sweep.surface_semantic_proposals(
        tmp_path, seen_path=tmp_path / "seen.jsonl")
    by_pair = {(p["canonical"], p["variant"]): p for p in surfaced}
    assert not set(run_rows[("Jason", "Jason Ma")]) - set(by_pair[("Jason", "Jason Ma")]), \
        "the plan row dropped an emitter field, so the flag would not reach a reader"


def test_run_report_counts_the_rows_the_flag_caught(tmp_path, monkeypatch, capsys):
    """clause 5 — the run says how many rows it flagged, beside the guard counts.

    A count, not just the flag's name: owed entry 1 is about proving the clause
    is alive on live data two weeks from now, and a line that prints a word
    whether or not anything matched cannot answer that. `Tool MCP`/`Tool MCP
    Service` is in the same run and is not counted, so a nonzero here is not the
    whole pool being flagged.
    """
    out = _flag_run(tmp_path, monkeypatch, capsys)

    # Parsed from the block under its own header, not from every indented
    # `word number` line in stdout: a number harvested off an unrelated line
    # would answer something other than "how many rows did this flag catch".
    counts = _review_flag_counts(out)
    assert counts == {"version_suffix_mismatch": 1, "bare_name_expansion": 1}, out
    assert "no merge withheld" in out, out


def _review_flag_counts(stdout: str) -> dict:
    """The `name count` lines under the run's `review flags` header, and only those.

    Parsing the whole transcript would let an unrelated indented `word number`
    line — an `[info]` line, a verdict tally — satisfy a count assertion, which is
    the opposite of what a count is for.
    """
    if "review flags" not in stdout:
        return {}
    counts = {}
    for line in stdout.split("review flags")[1].splitlines()[1:]:
        m = re.fullmatch(r" {4}([a-z_]+) +(\d+)", line)
        if m:
            counts[m.group(1)] = int(m.group(2))
        elif line.strip():
            break
    return counts


def test_the_replay_path_reports_the_flag_without_calling_an_engine(tmp_path, monkeypatch,
                                                                    capsys):
    """The item's own no-LLM reproduction path carries the flag too.

    `--replay` reads a judgments file and skips candidate generation and judging,
    so this is the seam a reviewer uses to re-check a week's proposals offline —
    and the flag block sits in the shared proposals loop, below the replay
    short-circuit, not inside the judging loop. One version pair, one #1175 pair
    as the control: the control is labelled nothing and downgraded by the guard,
    exactly as it was before this clause existed.
    """
    judgments = tmp_path / "semantic-verdicts-pairs-2099-01-01.jsonl"
    judgments.write_text("".join(json.dumps({
        "a": a, "b": b, "verdict": "same", "confidence": 0.9, "reason": "replayed",
    }) + "\n" for a, b in [("Mythos", "Mythos 5"), ("Tool MCP", "Tool MCP Service")]))

    _drive_main(tmp_path, monkeypatch,
                ["--replay", str(judgments), "--min-score", "4.0"],
                entities=FLAG_RUN_ENTITIES, neighbors=FLAG_RUN_NEIGHBORS)
    out = capsys.readouterr().out

    rows = _row_lines(tmp_path / "semantic-proposals-2099-01-01.jsonl")
    assert rows[("Mythos", "Mythos 5")]["review_flag"] == "version_suffix_mismatch", rows
    assert rows[("Tool MCP", "Tool MCP Service")]["review_flag"] is None, rows
    assert _review_flag_counts(out) == {"version_suffix_mismatch": 1}, out


# The committed bytes clause 6 names: the run the item's counts are quoted from,
# copied verbatim out of the runtime tree into the vault so a reader can
# re-derive 89 and 48 from versioned bytes rather than from a directory that
# rotates. Its size is quoted in the clause, so it is a number the node measures
# and prints, never one it asserts as fixed.
WITNESS_ARTIFACT = Path.home() / "obsidian/backlog/data/semantic-proposals-2026-09-30.jsonl"


def test_the_quoted_run_counts_re_derive_from_the_committed_witness():
    """clause 6 — the report's numbers are a `wc -l` away, on committed bytes.

    `~/lloyd-data/_pipeline/memory-graph/` is a runtime tree with no history: the
    file these counts came from can be rotated before anyone checks them, which is
    the exact failure #1869's witness-artifact clause exists to close. So this
    reads the vault copy — `wc -l` for the 89 `same` verdicts the item quotes, a
    `grep -c` for its 48 merge-action rows — and then runs the predicate over
    those same rows, which is the half that lets a reader audit the flag's rate
    rather than take it on trust.
    """
    assert WITNESS_ARTIFACT.exists(), (
        f"{WITNESS_ARTIFACT} is the clause-6 witness and is not on disk — the "
        "quoted counts would be uncheckable from any versioned file")

    text = WITNESS_ARTIFACT.read_text()
    lines = [ln for ln in text.splitlines() if ln.strip()]
    rows = [json.loads(ln) for ln in lines]
    merge_rows = [r for r in rows if r.get("action") == "merge"]
    assert len(lines) == 89, f"wc -l says {len(lines)}, not the 89 the item quotes"
    assert len(merge_rows) == 48, f"48 merge-action rows expected, got {len(merge_rows)}"

    flagged = {(r["canonical"], r["variant"]) for r in merge_rows
               if ser.name_shape_review_flag(r["canonical"], r["variant"])
               == ser.REVIEW_FLAG_VERSION_SUFFIX}
    # Eleven, where the triage scan reported ten: the extra row is
    # `Megatron-LM`/`Megatron`, whose coda is a release WORD (`lm`) rather than the
    # digit/`v3`/`+`/`∞` shapes that scan looked for. Flagging it is the whole
    # design in one row: #1175 clause 4 rules that the GUARD must stay off that
    # pair, which it does — `test_review_flags_never_change_what_merge_allowed_returns`
    # pins `(True, "ok")` for pairs of this shape — while a reviewer now sees the
    # base-vs-release shape named.
    assert ("Megatron-LM", "Megatron") in flagged, sorted(flagged)
    assert len(flagged) == 11, sorted(flagged)
    # Every one of them read `guard_reason: null` in the run — the reason the plan
    # read as 48 clean merges — so this flag, and not a guard, is the only thing
    # that can surface them to whoever reviews the section.
    unguarded = [r for r in merge_rows if (r["canonical"], r["variant"]) in flagged]
    assert all(r.get("guard_reason") is None for r in unguarded), unguarded


# ---------------------------------------------------------------------------
# #3536 — one variant under two live canonicals, visible on the row
#
# Every guard in this script judges ONE pair, so a variant proposed under two
# canonicals arrives as two individually-clean rows and a reviewer who approves each on
# its own merits authorises a transitive collapse of two live entities. The live witness
# carried into the record: `DeepSeek 4.1 Flash` -> `DeepSeek-V4-Flash` (conf 0.95) and ->
# `DeepSeek-V4.1-Flash` (conf 1.00), both `action: merge`, `guard_reason: null`,
# `review_flag: null`, both canonicals live entity dirs with 11 fact files each. The
# `Claude Code CLI` and `RTX 6000 Blackwell` shapes below are the two that appeared
# together inside the single dated file of 2026-09-30.
# ---------------------------------------------------------------------------


def test_a_variant_under_two_canonicals_is_marked_in_both_written_files(tmp_path):
    """Clause 1: the marker is on the row, in the dated file and in the record.

    The marker's VALUE is the list of canonicals rather than a bare boolean: a reviewer
    deciding one row has to see which other live name it would collapse into. And a row
    that maps to exactly one canonical gets `multi_canonical: False` rather than no key,
    so the field's absence in a pre-#3536 record cannot be read as a checked-and-clean
    row.
    """
    dated, cumulative, latest = _paths(tmp_path)

    ser.emit_proposals(
        [_proposal("DeepSeek-V4-Flash", "DeepSeek 4.1 Flash", 0.95),
         _proposal("DeepSeek-V4.1-Flash", "DeepSeek 4.1 Flash", 1.00),
         _proposal("Qwen3-TTS", "qwen 3 tts", 0.9)],
        run_log=dated, cumulative=cumulative, latest=latest)

    for path, label in ((dated, "the dated file"), (cumulative, "the record")):
        rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
        colliding = [r for r in rows if r["variant"] == "DeepSeek 4.1 Flash"]
        assert len(colliding) == 2, (label, colliding)
        for r in colliding:
            assert r["multi_canonical"] == ["DeepSeek-V4-Flash",
                                            "DeepSeek-V4.1-Flash"], (label, r)
        for r in rows:
            if r["variant"] != "DeepSeek 4.1 Flash":
                assert r["multi_canonical"] is False, (
                    f"{label} marked a variant that maps to one canonical: {r}")


def test_a_collision_formed_across_two_runs_is_marked_on_the_later_run(tmp_path):
    """Clause 2: the union of the prior record and this run is the scope.

    Run 1 emits one row, run 2 emits the other, and no pair is judged again. Read back
    through the sweep's real loader, which is the path the reviewer actually takes —
    `emit_proposals` points `latest` at the cumulative record, so a marker that lived
    only in the dated file, or only over this run's rows, would leave both 2026-09-30
    collisions unlabelled forever.
    """
    run1, cumulative, latest = _paths(tmp_path)
    run2 = tmp_path / "p-2.jsonl"

    ser.emit_proposals([_proposal("CLI", "Claude Code CLI", 0.9)],
                       run_log=run1, cumulative=cumulative, latest=latest)
    first = [json.loads(l) for l in cumulative.read_text().splitlines() if l.strip()]
    assert first[0]["multi_canonical"] is False, (
        "a lone row was marked before anything could collide with it")

    newer = _proposal("Claude Code", "Claude Code CLI", 0.95)
    newer["proposed_at"] = "2026-09-19T00:00:00+00:00"
    ser.emit_proposals([newer], run_log=run2, cumulative=cumulative, latest=latest)

    seen = sweep.load_semantic_proposals(tmp_path)
    assert len(seen) == 2, seen
    for r in seen:
        assert r["multi_canonical"] == ["CLI", "Claude Code"], r
    by_canon = {r["canonical"]: r for r in seen}
    # Each row keeps its own provenance across the marking: the label is added to the
    # row that already existed, and the earlier row's `first_seen_at` is the run that
    # surfaced it (#1410's rule), not the run that noticed it collides.
    assert by_canon["CLI"]["first_seen_at"] == "2026-09-12T00:00:00+00:00" and \
            by_canon["Claude Code"]["first_seen_at"] == "2026-09-19T00:00:00+00:00", (
        "a row's provenance was rewritten by the later run: "
        f"{by_canon['CLI']['first_seen_at']} / "
        f"{by_canon['Claude Code']['first_seen_at']}")


def test_marking_labels_only_and_the_sweep_still_returns_both_rows(tmp_path):
    """Clause 3: nothing withheld, no emitted field moved, no pair re-judged.

    The two claims that matter to whoever reads the queue: both rows are still there for
    the sweep (this is not a veto wearing a label), and every field each row was emitted
    with is the field it was written with — the marker is additive.
    """
    dated, cumulative, latest = _paths(tmp_path)
    a = _proposal("RTX PRO 6000", "RTX 6000 Blackwell", 0.88)
    b = _proposal("RTX Pro 6000 Blackwell", "RTX 6000 Blackwell", 0.99)
    # main() writes review_flag on every proposal (None when unremarkable); _proposal
    # omits the key. Set here so the assertion is about a row surviving marking
    # unchanged. The 2026-09-30 RTX pair carried version_suffix_mismatch on ONE row.
    a["review_flag"] = None
    b["review_flag"] = "version_suffix_mismatch"
    fields = ("canonical", "variant", "action", "confidence", "guard_reason",
              "review_flag")
    before = sorted(str({k: r[k] for k in fields}) for r in (a, b))

    ser.emit_proposals([a, b], run_log=dated, cumulative=cumulative, latest=latest)

    seen = sweep.load_semantic_proposals(tmp_path)
    assert len(seen) == 2, f"a row was withheld: {seen}"
    after = sorted(str({k: r[k] for k in fields}) for r in seen)
    assert after == before, f"an emitted field moved:\n{before}\n{after}"
    assert [r["multi_canonical"] for r in seen] == [
        ["RTX PRO 6000", "RTX Pro 6000 Blackwell"]] * 2, (
        "a colliding row lost its marker, or only one of the two was marked: "
        f"{[r['multi_canonical'] for r in seen]}")


def test_marked_variants_are_counted_in_the_counts_and_the_run_report(
        tmp_path, monkeypatch, capsys):
    """Clause 4: the count is in `emit_proposals`'s return and in the report, quiet at 0.

    Driven through `main()` because the report is the surface a human reads, and the
    count comes out of the run's own counts rather than a second scan of the file — an
    edit to the marker cannot then leave the report describing a set it no longer
    computes. The quiet case is pinned with it: a line printed on every run reads as
    decor and gets skipped, which is why the guard-downgrade and review-flag blocks
    above it print only when non-empty.
    """
    quiet = tmp_path / "quiet"
    quiet.mkdir()
    _drive_main(quiet, monkeypatch, [])
    out = capsys.readouterr().out
    assert "multi_canonical" not in out, (
        "a run whose every variant maps to one canonical printed a collision count")

    clash = tmp_path / "clash"
    clash.mkdir()
    _drive_main(clash, monkeypatch, ["--min-score", "0"],
                entities=["DeepSeek-V4-Flash", "DeepSeek-V4.1-Flash",
                          "DeepSeek 4.1 Flash"],
                neighbors={"DeepSeek-V4-Flash": {"n1", "n2", "n3"},
                           "DeepSeek-V4.1-Flash": {"n1", "n2", "n3"},
                           "DeepSeek 4.1 Flash": {"n1"}})
    out = capsys.readouterr().out
    assert "variants proposed under >1 canonical" in out, out[-1500:]
    block = out.split("variants proposed under >1 canonical")[1]
    assert "multi_canonical" in block.splitlines()[1], block[:300]
    assert "1" in block.splitlines()[1], block[:300]


def test_the_run_report_prints_the_marked_count_only_when_there_is_one(
        tmp_path, monkeypatch, capsys):
    """Clause 4, across the process seam: main()'s own stdout, both ways.

    Driven through `_drive_main`, which runs the real `main()` against tmp_path, so the
    assertion is on the text an operator reading the #67 run log sees — not on a count
    dict. The collision is seeded in the accumulated record rather than produced by two
    judged pairs, because the run's two `same` verdicts both pick the shorter name as
    canonical and so emit one canonical for one variant; seeding is also the shape the
    clause is about, a collision the run did not itself create.
    """
    seeded = tmp_path / "semantic-proposals-cumulative.jsonl"
    seeded.write_text(json.dumps({
        "canonical": "DeepSeek-V4-Flash", "variant": "intel-agent-pipeline-config",
        "action": "alias_only", "verdict": "same", "confidence": 0.7,
        "reason": "seed", "guard_reason": None, "review_flag": None,
        "first_seen_at": "2026-09-12T00:00:00+00:00",
        "last_seen_at": "2026-09-12T00:00:00+00:00",
    }) + "\n", encoding="utf-8")

    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "variants proposed under >1 canonical" in out, out
    assert re.search(r"multi_canonical\s+1\b", out), out

    seeded.unlink()
    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "variants proposed under >1 canonical" not in out, (
        "the block printed on a run whose record has no collision, so the line stops "
        f"meaning anything: {out}")


# ---------------------------------------------------------------------------
# #3758 — a row's `action` is a snapshot of one day's store, so the durable
# record must be re-guarded the next time it is written
#
# `merge_allowed` decides `merge` vs `alias_only` from `count_facts` and
# `entity_degree` on the store AS IT STANDS on emission day. The row then lives in
# `semantic-proposals-cumulative.jsonl` — which the retention sweep holds
# (`retention-sweep.py`'s `MEMORY_GRAPH_HELD_NAMES`), so it can never age out — and
# `merge_proposals` refreshes `last_seen_at` on a re-statement but never re-asks the
# guard. Live witness, both rows of it re-guarded with the real function on
# 2026-11-04: `Best-of <- Best-of-N` and `Jason <- Jason Ma`, both `action: merge`,
# both refused today by `variant_too_many_facts` (the smaller side holds 7 fact files
# against `MERGE_VARIANT_MAX_FACTS = 3`) — 2 of the 73 `action: merge` rows in the
# record. The same day's own run re-emitted the first pair the OTHER way round as
# `alias_only` with that guard, so the reviewer's file held "merge this" and "too big
# to merge" for one pair with no row saying which reading is current. The harm is
# published too: `kg_hygiene.merge_queue_report` ages the queue off the oldest
# `first_seen_at` of the `action == "merge"` rows, and on 2026-11-04 that age was 35
# days, anchored on the `Jason` row the guard would refuse.
#
# `count_facts` is the outside world here, so the tests patch it rather than the
# guard: `merge_allowed` itself is the thing under test on every one of these paths.
# The fact counts are the live witness's (7 and 13 on the `Best-of` pair, which is
# why the reason is the smaller-side rule and not `combined_facts_over_cap`: 7 + 13
# is under the cap of 25).
# ---------------------------------------------------------------------------

OUTGROWN_FACTS = {"Best-of": 7, "Best-of-N": 13, "Jason": 2, "Jason Ma": 3}


def _seed_record(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _record_rows(path):
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _stored_row(canonical, variant, first_seen, facts_free=False):
    """A merge row as the record holds it: emitted on `first_seen`, guard passed."""
    return {
        "canonical": canonical, "variant": variant, "action": "merge",
        "verdict": "same", "confidence": 0.93, "reason": "seed",
        "guard_reason": None, "review_flag": None,
        "first_seen_at": first_seen, "last_seen_at": first_seen,
    }


def test_a_record_merge_row_the_store_has_outgrown_is_written_as_alias_only(
        tmp_path, monkeypatch):
    """Clause 1: the guard is re-run over the accumulated rows when the record is written.

    The outgrown row is SEEDED rather than emitted by this run, because that is the
    defect: `Best-of <- Best-of-N` passed the guard on 2026-10-21 and this run did not
    judge it again — the store grew underneath a row nobody re-asked. Read back through
    the sweep's real loader, which follows `latest` to the cumulative record, because
    that is the file a human approves merges from; a downgrade that lived only in this
    run's dated file would leave the reviewer's copy offering the merge.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00")])

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest, neighbors={})

    rows = {r["canonical"]: r for r in _record_rows(cumulative)}
    assert rows["Best-of"]["action"] == "alias_only", (
        "a merge row the guard refuses today was rewritten to the record unchanged: "
        f"{rows['Best-of']}")
    assert counts["outgrown_merge_rows"] == 1, counts
    # The reviewer's own path sees the downgrade, not just the file on disk.
    seen = {r["canonical"]: r for r in sweep.load_semantic_proposals(tmp_path)}
    assert seen["Best-of"]["action"] == "alias_only", seen["Best-of"]


def test_a_downgraded_row_names_the_guard_and_a_current_row_stays_a_clean_merge(
        tmp_path, monkeypatch):
    """Clause 2: `stale_guard_reason` names the guard that now fires, and nothing else gains it.

    The field is the whole point of the label: `guard_reason` stays as emitted
    (`null` — the guard passed on emission day), so a downgraded row would otherwise
    read as an alias-only proposal that carries no reason, and a reader could not tell
    "alias-only from the day it was judged" apart from "alias-only because the store
    grew". The `Jason` pair is the second half of the live witness and stays a merge:
    2 facts on the smaller side is under the cap of 3, so the pass must leave it
    claiming nothing — a field stamped on every row labels nothing.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00"),
        _stored_row("Jason", "Jason Ma", "2026-09-30T00:00:00+00:00")])

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest, neighbors={})

    rows = {r["canonical"]: r for r in _record_rows(cumulative)}
    outgrown = rows["Best-of"]
    assert outgrown["action"] == "alias_only" and \
        outgrown["stale_guard_reason"] == "variant_too_many_facts", outgrown
    assert outgrown["guard_reason"] is None, (
        "the guard that fired on emission day was overwritten by the one that fired "
        f"today: {outgrown['guard_reason']}")
    current = rows["Jason"]
    assert current["action"] == "merge", current
    assert "stale_guard_reason" not in current, (
        f"a row the guard still allows was stamped anyway: {current}")
    assert dict(counts["outgrown_guard_reasons"]) == {"variant_too_many_facts": 1}, \
        counts


def test_the_outgrown_pass_removes_no_row_and_moves_no_other_field(
        tmp_path, monkeypatch):
    """Clause 3: labelling-and-downgrading, not deleting — #1410's record is intact.

    The item left the scope call open ("drop the row, or label it") and the answer here
    is to keep it: dropping would erase the LLM verdict behind the row and silently
    shrink the record #1410 exists to protect, and `count_facts`/`entity_degree` only
    grow, so a stale row can never become safe again and has no other exit but this
    label. Every row's identity, verdict, confidence and both dates are asserted
    against the pre-write snapshot, including on the row whose `action` moved.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    seeded = [
        _stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00"),
        _stored_row("Jason", "Jason Ma", "2026-09-30T00:00:00+00:00"),
        {"canonical": "Qwen3-TTS", "variant": "qwen 3 tts", "action": "alias_only",
         "verdict": "same", "confidence": 0.7, "reason": "seed",
         "guard_reason": "below_merge_threshold", "review_flag": None,
         "first_seen_at": "2026-09-12T00:00:00+00:00",
         "last_seen_at": "2026-09-12T00:00:00+00:00"},
    ]
    _seed_record(cumulative, seeded)
    fields = ("canonical", "variant", "verdict", "confidence", "first_seen_at",
              "last_seen_at", "guard_reason", "reason", "review_flag")
    before = sorted(str({k: r[k] for k in fields}) for r in seeded)

    counts = ser.emit_proposals(
        [_proposal("Isaac Lab", "IsaacLab", 0.91)],
        run_log=dated, cumulative=cumulative, latest=latest, neighbors={})

    after_rows = _record_rows(cumulative)
    assert len(after_rows) == 4, (
        f"the pass was asked to move no row: 3 seeded + 1 emitted, got {after_rows}")
    after = sorted(str({k: r[k] for k in fields}) for r in after_rows
                   if r["canonical"] != "Isaac Lab")
    assert after == before, f"a field besides `action` moved:\n{before}\n{after}"
    assert counts["cumulative"] == 4, counts


def test_emit_proposals_still_writes_the_record_when_handed_no_graph(
        tmp_path, monkeypatch):
    """Clause 4: the re-guard is optional, so every graph-free caller is untouched.

    `emit_proposals` has no graph in scope of its own — `neighbors` is built in `main`
    from `load_graph()`/`build_neighbors()` — and ~15 existing tests call it with no
    graph at all (`tests/test_semantic_entity_resolution.py:194,303,320,333,358,430,
    447,458,464,478,562,569`), which is what keeps #744/#1410/#3122/#3536's tests
    unchanged. With no graph there is no store to ask, so the honest answer is to
    re-guard nothing and write the row as emitted; the assertion is that the outgrown
    row SURVIVES the call unlabelled, which is what makes the default a skip rather
    than a silent veto.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00")])

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest)

    rows = _record_rows(cumulative)
    kept = [r for r in rows if r["canonical"] == "Best-of"]
    assert len(kept) == 1 and kept[0]["action"] == "merge", (
        "a graph-free emit rewrote or dropped a row it had no store to judge: "
        f"{kept}")
    assert "stale_guard_reason" not in kept[0], kept[0]
    assert counts["outgrown_merge_rows"] == 0, counts


def test_the_run_report_counts_the_outgrown_rows_and_is_quiet_at_zero(
        tmp_path, monkeypatch, capsys):
    """Clause 5, across the process seam: main()'s own stdout, both ways.

    Driven through `_drive_main`, so the assertion is on the text an operator reads in
    the #67 run log and not on a count dict — the run must be able to say "N merge rows
    in the record the store has outgrown" without anyone re-implementing this item's
    probe. The outgrown pair is `Browser`/`Browser Tool`, the #1175 suffix-asymmetry
    shape, which a name-shape guard refuses with no facts on either side: the seeded
    row is outgrown by shape, so the run's patched `count_facts` (everything at 0, for
    every test in this file) cannot make the test's premise depend on it. The quiet run
    then proves the line is a signal and not decor, and is proven non-vacuous by the
    merge row it still holds.
    """
    seeded = tmp_path / "semantic-proposals-cumulative.jsonl"
    _seed_record(seeded, [
        _stored_row("Browser", "Browser Tool", "2026-10-21T00:00:00+00:00")])

    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "merge rows the record has outgrown" in out, out[-1500:]
    block = out.split("merge rows the record has outgrown")[1]
    # The existing blocks' shape: the reason left-padded at 30 columns, the count after
    # it, four spaces in — the same lines `guard_downgrades` and `review_flags` print.
    assert re.search(r"^ {4}suffix_asymmetry\s+1$", block, re.M), block[:300]

    seeded.unlink()
    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "merge rows the record has outgrown" not in out, (
        f"the block printed on a run whose every merge row still passes: {out}")
    held = [r for r in _record_rows(seeded) if r["action"] == "merge"]
    assert held, "the quiet run held no merge row at all, so its silence proved nothing"


# ---------------------------------------------------------------------------
# #4063 — the record re-check now EDITS rows, so the file it edits needs the
# revert path the neighbouring rewrite already has.
#
# `emit_proposals` refreshed `semantic-proposals-cumulative.jsonl` with
# `tmp.replace(cumulative)` and took no copy of the outgoing file, while
# `compact_verdict_cache` in the same module copies to `<name>.<stamp>.bak` and
# prunes via the sweep's `prune_old_backups` before its own replace. That
# asymmetry was cosmetic until #3758 made the record re-check mutate stored rows:
# `downgrade_outgrown_merges` flips `action` from `merge` to `alias_only` and adds
# `stale_guard_reason`, so one rewrite can now quietly redecide a proposal a human
# may already be reading. The 2026-11-11 weekly run (#67) counted 3 such rows and
# the record it wrote carries the marker on 2 of them; the third row's previous
# `action` existed only in the file that rewrite replaced, and the count of it in
# `autonomy-runs/67/run_67_20261111_112602.md` never says WHICH pair.
#
# The ask is the discipline the file already uses, not a new mechanism: copy the
# outgoing record, then hand the rotation to the sweep's own `prune_old_backups`.
# The guard, the marker, the dated file and the `latest` link are unchanged, so
# clause 4 pins exactly that: the backup is the only difference this makes.
# ---------------------------------------------------------------------------

#: Same name shape `compact_verdict_cache` writes and `prune_old_backups` globs:
#: `<name>.<UTC stamp>.bak`.
CUM_BAK_RE = re.compile(
    r"^semantic-proposals-cumulative\.jsonl\.(\d{8}T\d{6}Z)\.bak$")


def _cum_baks(tmp_path):
    return sorted(tmp_path.glob("semantic-proposals-cumulative.jsonl*.bak"))


def _clock(instant):
    """A stand-in for the `datetime` CLASS the emitter imports, whose `now()` always
    reads one fixed prebuilt instant.

    The caller builds `instant` from the REAL class and passes it in, rather than
    having this helper read `ser.datetime` itself: the whole point of the caller is to
    replace that name, so by the second loop iteration `ser.datetime` is a previous
    `_Clock` and building an instant from it is `_Clock(2026, 11, 12, ...)`. Naive is
    enough on purpose — the emitter calls `now(timezone.utc)` and only ever
    `strftime`s the result, so what is being controlled is the printed second, not a
    comparison. Controlling it is the point: two invocations of one date must not
    collide on one backup name (#3122's calibrate-then-slice recipe calls the emitter
    several times in one run, so the stamp has to reach the second)."""

    class _Clock:
        @staticmethod
        def now(_tz=None):
            return instant

        @staticmethod
        def strptime(text, fmt):
            return instant.strptime(text, fmt)

    return _Clock


def test_a_refreshed_record_is_copied_out_first_so_the_flip_is_readable_backwards(
        tmp_path, monkeypatch):
    """Clause 1: the outgoing content is copied to `<name>.<UTC-stamp>.bak` BEFORE
    the replace, so the row the re-check flipped can be read as it stood.

    The outgrown row is seeded, not emitted — #3758's own shape: this run never
    judged `Best-of <- Best-of-N`, the store grew underneath it — so the ONLY
    artifact that can still show `action: merge` for that pair is the copy this
    call takes. Asserted against the exact bytes the record held before the call,
    because a copy made after the replace would be the new file and would prove
    nothing; and the name carries a UTC stamp to the second, so several
    invocations of one date (the skill's calibrate-then-slice recipe, #3122) get
    distinct files instead of overwriting each other.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00")])
    before = cumulative.read_bytes()

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest, neighbors={})

    assert counts["outgrown_merge_rows"] == 1, counts
    baks = _cum_baks(tmp_path)
    assert len(baks) == 1, f"one rewrite, one backup: {[b.name for b in baks]}"
    stamp = CUM_BAK_RE.match(baks[0].name)
    assert stamp, f"the name is not <name>.<UTC-stamp>.bak: {baks[0].name}"
    ser.datetime.strptime(stamp.group(1), "%Y%m%dT%H%M%SZ")  # raises if not an instant
    assert baks[0].parent == tmp_path, "the copy belongs beside the record it copies"
    assert baks[0].read_bytes() == before, (
        "the backup is not the OUTGOING record, so a downgrade cannot be read "
        "backwards from it")
    held = {r["canonical"]: r for r in _record_rows(baks[0])}
    assert held["Best-of"]["action"] == "merge", held["Best-of"]
    assert "stale_guard_reason" not in held["Best-of"], held["Best-of"]
    # The live record moved, which is what makes the copy worth having.
    now = {r["canonical"]: r for r in _record_rows(cumulative)}
    assert now["Best-of"]["action"] == "alias_only", now["Best-of"]


def test_six_refreshes_leave_five_backups_pruned_by_the_sweep_own_function(
        tmp_path, monkeypatch):
    """Clause 2: the rotation is bounded by the sweep's `prune_old_backups` — the
    function `compact_verdict_cache` calls — and not by a second copy of pruning.

    Two halves, because the cheap way to pass this clause is a private keep-5 loop
    that behaves identically until somebody changes the sweep's rule and only one
    of the two files follows. Behavioural: six successive writes leave 5 `.bak`,
    the newest kept and the oldest gone. Routing: the spy replaces
    `_sweep_prune_old_backups` — the loader that hands `compact_verdict_cache` its
    pruner — delegates to the function that loader really returns, and asserts
    every call named the cumulative record with the verdict cache's keep count. A
    local prune leaves the spy uncalled, and before that assertion is read the spy
    itself is shown to be the sweep's function, so neither half can be satisfied
    by a copy of the pruning logic.

    Two things are pinned rather than depended upon, because both would otherwise
    rot this test into a tautology: the copy preserves mtime, since
    `prune_old_backups` orders on mtime and not on name; and the six writes get
    six distinct stamps, since six same-named copies are ONE file and would show
    up as a rotation that pruned four.
    """
    import os
    import shutil

    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Jason", "Jason Ma", "2026-09-30T00:00:00+00:00")])
    # The sweep is imported by path by both this file and the module's own loader,
    # so the pruner this spy delegates to is a function read off the script file in
    # THIS checkout — the same definition the loader resolves, not a copy of it.
    _spec = importlib.util.spec_from_file_location(
        "_4063_sweep_behind_the_loader",
        str(Path(inspect.getsourcefile(ser)).parent / "entity-resolution-sweep.py"))
    _sweep = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_sweep)          # the sweep module THIS repo holds
    real_prune = _sweep.prune_old_backups

    def _loader_says_the_sweep_function():
        return real_prune

    monkeypatch.setattr(ser, "_sweep_prune_old_backups", _loader_says_the_sweep_function)
    seen: list[tuple[str, int]] = []

    def _spy_prune(path, keep=3, pattern=None):
        seen.append((Path(path).name, keep))
        return real_prune(path, keep=keep, pattern=pattern)

    monkeypatch.setattr(ser, "_sweep_prune_old_backups", lambda: _spy_prune)
    # Pin 1: the emitter and the cache compactor share ONE pruner route, so the spy
    # above is watching the rotation it claims to watch. Resolved through
    # `_sweep_prune_old_backups` rather than named, so this stays true when the
    # loader is itself faked by another node (#3744's test does the same thing).
    assert "_sweep_prune_old_backups()" in inspect.getsource(ser.compact_verdict_cache), (
        "`compact_verdict_cache` no longer reaches the sweep's pruner through the "
        "shared loader, so a keep count of 5 here is not the sweep's rule")
    assert "prune_old_backups" in inspect.getsource(ser._sweep_prune_old_backups), (
        "the shared loader no longer loads the sweep's pruner")
    assert real_prune.__module__ == _sweep.__name__ and real_prune.__name__ == "prune_old_backups"
    # Pin 2: the sweep orders the rotation by the two files' mtimes, so the mtime
    # spacing below is doing real work rather than decorating the assertion.
    _real_copy2 = shutil.copy2

    def _pin_mtime(src, dst, *a, **kw):
        out = _real_copy2(src, dst, *a, **kw)
        assert Path(dst).stat().st_mtime == Path(src).stat().st_mtime, (
            f"the copy of {src} did not preserve its mtime, and `prune_old_backups` "
            "orders the rotation on mtime alone — with every copy sharing the "
            "copying second, `keep=5` would delete five arbitrary backups")
        return out

    monkeypatch.setattr(ser.shutil, "copy2", _pin_mtime)

    real_dt = ser.datetime                    # the real class, before it is replaced
    created: list[Path] = []
    for i in range(6):
        # One distinct second per invocation, so six writes get six names, and one
        # distinct mtime per record, so the sweep's sort has a strict order to work
        # with instead of whatever the disk clock happened to read.
        monkeypatch.setattr(ser, "datetime",
                            _clock(real_dt(2026, 11, 12, 3, 0, i * 3)))
        os.utime(cumulative, (1_700_000_000 + i * 60, 1_700_000_000 + i * 60))
        ser.emit_proposals(
            [_proposal(f"Issue-{i}", f"issue {i} variant", 0.9, action="alias_only")],
            run_log=dated, cumulative=cumulative, latest=latest, neighbors={})
        fresh = [b for b in _cum_baks(tmp_path) if b not in created]
        assert len(fresh) == 1, (
            f"write {i} left {len(fresh)} new backups, not one: "
            f"{[b.name for b in _cum_baks(tmp_path)]}")
        created += fresh

    assert len({c.name for c in created}) == 6, (
        "two writes shared a backup name, so the count below is counting copies of "
        f"one file: {[c.name for c in created]}")
    survivors = _cum_baks(tmp_path)
    assert len(survivors) == 5, (
        f"the rotation kept {len(survivors)}, not the five the verdict cache keeps: "
        f"{[b.name for b in survivors]}")
    assert set(survivors) <= set(created), "the rotation produced a file it never wrote"
    assert created[0] not in survivors, (
        "the oldest backup survived while a newer one went, which is not a rotation")
    assert created[-1] in survivors, "the newest content must always be kept"
    assert seen and all(path == "semantic-proposals-cumulative.jsonl"
                        for path, _ in seen), (
        f"the rotation pruned something other than the cumulative record: {seen}")
    assert {keep for _, keep in seen} == {5}, (
        f"the rotation is not the verdict cache's keep count: {seen}")


def test_the_first_write_of_a_record_backs_up_nothing_and_a_later_one_does(tmp_path):
    """Clause 3: no record means nothing to back up, and the copy is not a
    by-product of the graph re-check.

    The first half is #1410's path: a missing record is merged into as an empty one
    and the run reports a rebuild, so a backup step that assumed the file exists
    would raise inside the emitter and take the proposal write with it — asserted
    as no `.bak` of any kind AND a returned count. The second half is the
    graph-free caller: the ~15 existing call sites pass `neighbors=None`, so
    `downgrade_outgrown_merges` never runs there, and the point is that the copy is
    a property of the WRITE, not of the re-check. The second write backs the first
    one up even though no row moved, which is what makes a stray rewrite by any
    future caller auditable too.
    """
    dated, cumulative, latest = _paths(tmp_path)

    first = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest)
    assert first["cumulative"] == 1, first
    assert list(tmp_path.glob("*.bak")) == [], (
        "the first write of a record that did not exist took a backup of nothing")

    second = ser.emit_proposals(
        [_proposal("Isaac Lab", "IsaacLab", 0.91)],
        run_log=dated, cumulative=cumulative, latest=latest)  # neighbors=None
    assert second["outgrown_merge_rows"] == 0, second
    baks = _cum_baks(tmp_path)
    assert len(baks) == 1, (
        "a graph-free refresh — no guard re-asked, no row moved — took no copy of "
        f"the record it replaced: {[b.name for b in baks]}")
    assert {r["canonical"] for r in _record_rows(baks[0])} == {"Qwen3-TTS"}


def test_the_backup_is_the_only_difference_a_refresh_makes(tmp_path, monkeypatch):
    """Clause 4: dated rows, the `latest` target and the returned counts are the
    values they already had — the copy adds a file and changes nothing else.

    Every number here is the value the base commit produces for this input,
    restated rather than derived from the code under test, so an implementation
    that wrote the dated file differently, re-pointed `latest`, or grew the
    returned counts to make the backup visible fails here. The sweep reads through
    `latest` (#744's contract), so a re-pointed link would widen a reviewer's
    queue with nothing in this file noticing — hence the queue is read back through
    the loader, not just the link.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: OUTGROWN_FACTS.get(e, 0))
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        _stored_row("Jason", "Jason Ma", "2026-09-30T00:00:00+00:00")])

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only"),
         _proposal("Isaac Lab", "IsaacLab", 0.91)],
        run_log=dated, cumulative=cumulative, latest=latest, neighbors={})

    assert counts["run"] == 2, counts
    assert counts["cumulative"] == 3, counts
    assert counts["multi_canonical_variants"] == 0, counts
    assert counts["outgrown_merge_rows"] == 0, counts
    assert counts["reset"] is False and counts["reset_from"] == 1, counts
    assert ".bak" not in str(counts), (
        "the returned counts grew a field for the backup, so every caller of this "
        f"function sees a shape it was not written for: {counts}")
    assert [json.loads(l)["canonical"] for l in
            dated.read_text().splitlines()] == ["Qwen3-TTS", "Isaac Lab"]
    assert str(latest.readlink()) == cumulative.name, (
        "the reviewer's path stopped naming the cumulative record")
    assert {r["canonical"] for r in sweep.load_semantic_proposals(tmp_path)} == {
        "Jason", "Qwen3-TTS", "Isaac Lab"}, "the queue a human reads changed"


# ---------------------------------------------------------------------------
# #4567 — the record holds a pair pointing BOTH ways, and no marker sees it
#
# `mark_multi_canonical` asks how many canonicals ONE variant has, so a two-cycle — where
# each of its two variants maps to exactly one canonical — can never satisfy it. Measured
# 2026-11-25 over the 205-row `semantic-proposals-cumulative.jsonl`: 9 pairs (18 rows),
# `multi_canonical` truthy on 8 rows and on 0 of those 18. A reviewer approving
# `Isaac Lab <- IsaacLab` sees no signal that `IsaacLab <- Isaac Lab` is live beside it,
# and 4 of the 9 accrued in the three weeks since task #67 last counted them. The names
# below are those live rows, at their live confidences; the destructive one — `action:
# merge` on BOTH sides — is `Joseph E. Gonzalez` / `Joseph Gonzalez`, conf 0.95 each.
# Whether the sweep should REFUSE such a row is the ruling #3536 deferred to a reviewer
# and is out of scope here: this labels.
# ---------------------------------------------------------------------------


def _cycle_fixture():
    """The clause-1 fixture, built fresh each call: `emit_proposals` mutates rows."""
    rows = [_proposal("Isaac Lab", "IsaacLab", 0.95),
            _proposal("IsaacLab", "Isaac Lab", 0.95),
            _proposal("Qwen3-TTS", "qwen 3 tts", 0.9)]
    # main() writes review_flag on every proposal and `_proposal` omits the key, so it is
    # set here: the parity clause compares that column and must see a real flag value on
    # one row and None on the others, not three absences.
    rows[0]["review_flag"] = "version_suffix_mismatch"
    rows[1]["review_flag"] = None
    rows[2]["review_flag"] = None
    return rows


def _key(row):
    return (row["canonical"], row["variant"])


def test_a_reversed_pair_is_marked_on_both_rows_in_both_written_files(tmp_path):
    """Clause 1: the label is on the row, in the dated file and in the record.

    The marker's VALUE spells the reversed row rather than a bare boolean, because whoever
    decides one row has to see which row contradicts it. The third row is what keeps the
    contract honest: its reversed pair is absent, so it must read `False` with the key
    PRESENT — a missing key in a record written before #4567 would otherwise read as a row
    that was checked and found clean, which is the same argument #3536 makes for
    `multi_canonical` at :1204.
    """
    dated, cumulative, latest = _paths(tmp_path)

    ser.emit_proposals(_cycle_fixture(), run_log=dated, cumulative=cumulative,
                       latest=latest)

    expected = {("Isaac Lab", "IsaacLab"): "IsaacLab <- Isaac Lab",
                ("IsaacLab", "Isaac Lab"): "Isaac Lab <- IsaacLab"}
    for path, label in ((dated, "the dated file"), (cumulative, "the record")):
        written = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
        assert len(written) == 3, (label, written)
        for r in written:
            assert "mutual_proposal" in r, (
                f"{label} omitted the key on {_key(r)}, so a reader cannot tell a "
                f"checked-and-clean row from a pre-#4567 one: {r}")
            if _key(r) in expected:
                assert r["mutual_proposal"] == expected[_key(r)], (label, r)
            else:
                assert r["mutual_proposal"] is False, (
                    f"{label} labelled a row whose reversed pair is not live: {r}")


def test_a_cycle_formed_across_two_runs_is_marked_when_the_next_run_writes(tmp_path):
    """Clause 2: the scope is the union of the prior record and this run's rows.

    All 9 cycles on the live record were formed this way — measured 2026-11-25, not one of
    the nine has both directions first seen on the same day (`Isaac Lab <- IsaacLab` on
    2026-09-30, its reverse on 2026-10-07) — so a marker computed over one invocation's
    rows would label none of them. Read back through the sweep's real loader, which is the
    path the reviewer takes, and the earlier row keeps its provenance: the label is added
    to the row that already existed and `first_seen_at` stays the run that surfaced it
    (#1410's rule), not the run that noticed the pair points both ways.
    """
    run1, cumulative, latest = _paths(tmp_path)
    run2 = tmp_path / "p-2.jsonl"

    first_counts = ser.emit_proposals(
        [_proposal("Isaac Lab", "IsaacLab", 0.95)],
        run_log=run1, cumulative=cumulative, latest=latest)
    first = _record_rows(cumulative)
    assert first_counts["mutual_proposal_rows"] == 0, first_counts
    assert len(first) == 1 and first[0]["mutual_proposal"] is False, (
        "a lone row was labelled before its reverse existed: "
        f"{first[0].get('mutual_proposal')}")

    back = _proposal("IsaacLab", "Isaac Lab", 0.95)
    back["proposed_at"] = "2026-10-07T00:00:00+00:00"
    counts = ser.emit_proposals([back], run_log=run2, cumulative=cumulative,
                               latest=latest)

    assert counts["mutual_proposal_rows"] == 2, (
        f"the run that closed the cycle counted only its own row: {counts}")
    seen = sweep.load_semantic_proposals(tmp_path)
    assert len(seen) == 2, f"a row was withheld: {seen}"
    labelled = {_key(r): r["mutual_proposal"] for r in seen}
    assert labelled == {("Isaac Lab", "IsaacLab"): "IsaacLab <- Isaac Lab",
                        ("IsaacLab", "Isaac Lab"): "Isaac Lab <- IsaacLab"}, (
        "both directions of the cycle were not labelled: "
        f"{sorted((r['mutual_proposal'], r['variant'], r['canonical']) for r in seen)}")

    # The dated file of the run that closed the cycle carries the label on the row it just
    # wrote, not only the merged record: that dated line is what a run log points at.
    dated_rows = _record_rows(run2)
    assert len(dated_rows) == 1, dated_rows
    assert dated_rows[0]["mutual_proposal"] == "Isaac Lab <- IsaacLab", dated_rows

    by_pair = {_key(r): r for r in seen}
    assert by_pair[("Isaac Lab", "IsaacLab")]["first_seen_at"] == (
        "2026-09-12T00:00:00+00:00"), (
        "the earlier run's provenance was rewritten by the run that labelled it: "
        f"{by_pair[('Isaac Lab', 'IsaacLab')]['first_seen_at']}")
    assert by_pair[("IsaacLab", "Isaac Lab")]["first_seen_at"] == (
        "2026-10-07T00:00:00+00:00"), by_pair[("IsaacLab", "Isaac Lab")]


def test_the_reversed_pair_label_moves_no_field_and_drops_no_row(tmp_path,
                                                                monkeypatch):
    """Clause 3: the same fixture run with the marker and without it writes one record.

    "Without" is the real alternative implementation rather than a claim in a comment:
    `mark_mutual_proposals` is patched out, so the second run writes the record this script
    wrote before #4567 and each of the seven fields is compared against it. Withholding is
    the failure this clause exists to forbid — whether the sweep should ever REFUSE a
    two-cycle row is the ruling #3536 gave a reviewer, not a round.
    """
    fields = ("action", "guard_reason", "review_flag", "confidence", "verdict",
              "first_seen_at", "last_seen_at")

    with_dir = tmp_path / "with"
    with_dir.mkdir()
    dated, cumulative, latest = _paths(with_dir)
    marked_counts = ser.emit_proposals(_cycle_fixture(), run_log=dated,
                                       cumulative=cumulative, latest=latest)
    marked = _record_rows(cumulative)

    monkeypatch.setattr(ser, "mark_mutual_proposals", lambda rows, pairs: 0)
    plain_dir = tmp_path / "without"
    plain_dir.mkdir()
    dated2, cumulative2, latest2 = _paths(plain_dir)
    plain_counts = ser.emit_proposals(_cycle_fixture(), run_log=dated2,
                                      cumulative=cumulative2, latest=latest2)
    plain = _record_rows(cumulative2)

    assert any(r["mutual_proposal"] for r in marked), (
        "the marked run labelled nothing, so every comparison below is vacuous")
    assert all("mutual_proposal" not in r for r in plain), (
        "the unmarked run still wrote the field, so these are not the two records this "
        "clause compares")
    assert len(marked) == len(plain) == 3, (
        f"a row appeared or vanished with the marker: {len(marked)} vs {len(plain)}")
    by_marked, by_plain = {_key(r): r for r in marked}, {_key(r): r for r in plain}
    assert set(by_marked) == set(by_plain), (
        f"the set of pairs under review changed: {set(by_marked) ^ set(by_plain)}")
    for k in by_marked:
        assert {f: by_marked[k][f] for f in fields} == {
            f: by_plain[k][f] for f in fields}, (
            f"the label moved a field on {k}: marked="
            f"{ {f: by_marked[k][f] for f in fields} } "
            f"unmarked={ {f: by_plain[k][f] for f in fields} }")
    assert marked_counts["run"] == plain_counts["run"] == 3, (
        marked_counts, plain_counts)
    assert marked_counts["cumulative"] == plain_counts["cumulative"] == 3, (
        marked_counts, plain_counts)


def test_the_marked_row_count_counts_rows_of_the_merged_record(tmp_path):
    """Clause 4, first half: the count is ROWS of the RECORD, not pairs and not this run.

    The cycle is SEEDED rather than emitted, so the number is one this run did not create
    and cannot see in its own rows: it emits one unrelated proposal and must report the 2
    rows of the pair already in the record. Rows, not variants, is the unit the clause
    names and the unit the reviewer works in — 9 pairs is 18 rows to notice — where
    `multi_canonical_variants` beside it stays a count of variants, and the two counts must
    not blur: a two-cycle is not a variant collision.
    """
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, [
        dict(_stored_row("Best-of", "Best-of-N", "2026-10-21T00:00:00+00:00"),
             action="alias_only"),
        dict(_stored_row("Best-of-N", "Best-of", "2026-10-28T00:00:00+00:00"),
             action="alias_only")])

    counts = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest)

    assert counts["run"] == 1, counts
    assert counts["cumulative"] == 3, counts
    assert counts["mutual_proposal_rows"] == 2, (
        "the count is not of the merged record's rows: "
        f"{counts['mutual_proposal_rows']} for 2 seeded cycle rows and 1 unmarked row")
    assert counts["multi_canonical_variants"] == 0, (
        f"a two-cycle was also booked as a variant collision: {counts}")
    rows = _record_rows(cumulative)
    others = [r for r in rows if _key(r) == ("Qwen3-TTS", "qwen 3 tts")]
    assert len(others) == 1 and others[0]["mutual_proposal"] is False, (
        f"the run's own row, whose reverse is not live, is not reading False: {others}")


def test_the_run_report_prints_the_marked_row_count_and_is_silent_at_zero(
        tmp_path, monkeypatch, capsys):
    """Clause 4, across the process seam: main()'s own stdout, both ways.

    Driven through `_drive_main`, so the assertion is on the text an operator reading the
    #67 run log sees and not on a counts dict, and the block is the same two-space label
    over a four-space padded entry as the `multi_canonical` block beside it. The cycle is
    seeded in the accumulated record because that is the shape of all 9 live pairs — a
    contradiction the run did not itself create — and the quiet case is pinned with it: a
    line printed on every run is decor and gets skipped, which is why the guard-downgrade,
    review-flag and `multi_canonical` blocks above it print only when non-empty.
    """
    quiet = tmp_path / "quiet"
    quiet.mkdir()
    _drive_main(quiet, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "mutual_proposal" not in out, (
        "a run whose record holds no reversed pair printed a count, so the line stops "
        f"meaning anything: {out[-700:]}")

    cyc = tmp_path / "cycle"
    cyc.mkdir()
    _seed_record(cyc / "semantic-proposals-cumulative.jsonl", [
        dict(_stored_row("Voice Agent", "Voice Agents", "2026-11-04T00:00:00+00:00"),
             action="alias_only"),
        dict(_stored_row("Voice Agents", "Voice Agent", "2026-10-07T00:00:00+00:00"),
             action="alias_only")])
    _drive_main(cyc, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "rows whose reversed pair is also live" in out, out[-900:]
    block = out.split("rows whose reversed pair is also live")[1]
    assert re.search(r"mutual_proposal\s+2\b", block), (
        f"the count printed is not the 2 rows of the seeded pair: {block[:300]}")


# ---------------------------------------------------------------------------
# #4568 — a man-page section suffix is not a release on either firing path
# ---------------------------------------------------------------------------


def test_a_man_section_is_read_off_the_raw_name_not_the_token_predicate():
    """clause 2 (#4568) — the token predicate is not narrowed to get there.

    `name_tokens` cannot see the parenthesis, so the section number is a bare
    `7` by the time `is_release_token` is asked; the reading has to come from
    the raw name, and every real version pair must keep firing.
    """
    assert ser.is_release_token("5") is True
    assert ser.is_release_token("7") is True
    assert ser.name_tokens("fanotify(7)") == {"fanotify", "7"}
    for a, b in VERSION_CODA_PAIRS + VERSION_CONFLICT_PAIRS:
        for pair in ((a, b), (b, a)):
            assert ser.is_version_suffix_asymmetry(*pair) is True, pair
    assert ser.release_tokens("fanotify(7)") == set()
    assert ser.release_tokens("Information Retrieval 11(5)") == {"11"}


def test_a_man_section_is_not_a_release_on_the_disagreement_path():
    """clause 3 (#4568) — shape 3 compares release sets, and a section is not one."""
    for pair in (("capabilities(7)", "capabilities(2)"),
                 ("Information Retrieval 11", "Information Retrieval 11(5)")):
        for p in (pair, pair[::-1]):
            assert ser.is_version_suffix_asymmetry(*p) is False, p
            assert ser.name_shape_review_flag(*p) is None, p


def test_a_man_section_row_reaches_the_reviewer_unflagged():
    """clause 4 (#4568) — the flag goes, the merge row stays in the record."""
    assert ser.name_shape_review_flag("fanotify", "fanotify(7)") is None
    assert ser.name_shape_review_flag("fanotify(7)", "fanotify") is None
    row = {"canonical": "fanotify", "variant": "fanotify(7)", "action": "merge"}
    assert ser.filter_artifact_proposals([row]) == [row]


# ══════════════════════════════════════════════════════════════════════════
# #4782 clauses 1-2: a clipped table cell never becomes the durable name, and a
# pair with no clean name at all is withheld from the record.
#
# Measured on 2026-12-02, before this change: 6 of task #67's 16 proposals named a
# live `...`-suffixed dir, 5 of those with the clipped name in `canonical` —
# `'Eyal Bl...' <- 'Eyal Bl'`, `'Safia Abda...' <- 'Safia Abda'`, `'Matt Dai...' <-
# 'Matt Dai'`, `'Krishna Prasad S...' <- 'Krishna Prasad S'`, `'Kay Malco...' <-
# 'Kay Malco'` — every one `verdict=same` at conf 0.95-1.0 with
# `guard_reason: null, review_flag: null`. The durable record holds 8 such rows, 6
# truncated-canonical. Nothing before this block could have caught it: the pass had
# ZERO hits for `entity_naming`, so it held no name-shape test of any kind.
# ══════════════════════════════════════════════════════════════════════════

# The five truncated-canonical pairs exactly as today's run wrote them.
TRUNCATED_CANONICAL_PAIRS = [
    ("Eyal Bl...", "Eyal Bl"),
    ("Safia Abda...", "Safia Abda"),
    ("Matt Dai...", "Matt Dai"),
    ("Krishna Prasad S...", "Krishna Prasad S"),
    ("Kay Malco...", "Kay Malco"),
]


def _facts_that_favour_the_clip(monkeypatch):
    """`count_facts` hands every `...` name a 100-file lead over its twin.

    The clause says the direction holds "even when the truncated side scores
    higher", and on the live tree that lead is real but small — `Eyal Bl...` holds
    7 fact files against `Eyal Bl`'s 3 (measured 2026-12-02 with
    `ls "$R/$name" | wc -l`) — so the test asserts the invariant with a lead no
    future re-measurement of the live tree can quietly shrink to zero. Nothing here
    reads the live facts root: `entity_degree` is pinned to 0 so the only signal is
    the one this helper sets.
    """
    monkeypatch.setattr(ser, "count_facts",
                        lambda e: 100 if e.endswith("...") else 1)
    monkeypatch.setattr(ser, "entity_degree", lambda e, n: 0)


def test_a_clipped_name_never_wins_canonical_when_the_other_side_is_clean(monkeypatch):
    """clause 1 — the clean name is `canonical`, at any score, in either order."""
    _facts_that_favour_the_clip(monkeypatch)
    for clipped, full in TRUNCATED_CANONICAL_PAIRS:
        for order in ((clipped, full), (full, clipped)):
            assert ser.pick_canonical(*order, {}) == (full, clipped), order


def test_the_ellipsis_arm_returns_before_the_score_arms_are_called(monkeypatch):
    """clause 1 — pinned structurally, not just by an outcome it could tie.

    `count_facts` and `entity_degree` raise here, so the arm passes only if it
    answers before either is reached. That is the difference between this clause
    and a tie-break tweak: the 2026-12-02 rows are the score arm's doing — the
    clipped side had the facts (7 against 3), and the old ordering had no name-shape
    test at all to overrule it.
    """
    def _boom(*a, **k):
        raise AssertionError("the score arms must not run for a clipped pair")

    monkeypatch.setattr(ser, "count_facts", _boom)
    monkeypatch.setattr(ser, "entity_degree", _boom)
    assert ser.pick_canonical("Alpha System...", "Beta System", {}) == (
        "Beta System", "Alpha System...")


def test_the_direction_holds_whichever_way_the_lengths_fall(monkeypatch):
    """clause 1 — the arm is the shipped predicate, not a length rule in disguise.

    `Kay Malco...` (12 characters) is LONGER than both its twins (`Kay Malcolm` 11,
    `Kay Malco` 9), so an ordering that trusted the shorter name would agree there by
    accident. `Safia Abd...` (12) is SHORTER than its completion `Safia Abdalla` (13),
    and that is the shape a shorter-name rule gets WRONG: it would mint the clip as the
    durable name. The two pairs therefore point opposite ways for a length rule and the
    same way for this arm, which asks `is_ellipsis_truncated_name` and nothing else —
    asserted as calls, because `len()` of two string literals is a fact about this file
    and cannot fail. `count_facts` and `entity_degree` are pinned equal so no score can
    be the reason either.
    """
    monkeypatch.setattr(ser, "count_facts", lambda e: 5)
    monkeypatch.setattr(ser, "entity_degree", lambda e, n: 0)
    assert ser.is_ellipsis_truncated_name("Kay Malco...") is True
    assert ser.is_ellipsis_truncated_name("Kay Malcolm") is False
    assert ser.is_ellipsis_truncated_name("Safia Abd...") is True
    assert ser.is_ellipsis_truncated_name("Safia Abdalla") is False
    assert ser.pick_canonical("Kay Malco...", "Kay Malcolm", {}) == (
        "Kay Malcolm", "Kay Malco...")
    assert ser.pick_canonical("Kay Malco...", "Kay Malco", {}) == (
        "Kay Malco", "Kay Malco...")
    assert ser.pick_canonical("Safia Abd...", "Safia Abdalla", {}) == (
        "Safia Abdalla", "Safia Abd...")


def test_a_pair_with_no_ellipsis_keeps_the_old_ordering(monkeypatch):
    """clause 1 — the arm is a guard on one shape, not a reordering."""
    _facts_that_favour_the_clip(monkeypatch)
    # Neither name carries `...`, so the helper gives both 1 fact: tied scores,
    # shorter name, then alpha — the ordering that shipped, unchanged.
    assert ser.pick_canonical("Nightly Reflection", "Nightly reflection", {}) == (
        "Nightly Reflection", "Nightly reflection")
    # 11 characters against 12: the shorter name wins the tie, as it always did.
    assert ser.pick_canonical("Zeta System", "Alpha System", {}) == (
        "Zeta System", "Alpha System")
    # A higher score still wins when neither side is clipped.
    monkeypatch.setattr(ser, "count_facts", lambda e: 9 if e == "Beta" else 1)
    assert ser.pick_canonical("Alpha", "Beta", {}) == ("Beta", "Alpha")


def test_a_pair_whose_two_names_are_both_clipped_is_withheld(capsys):
    """clause 2 — withheld from the returned set, and the count line printed.

    `'Kathryn Grayson Na...' <- 'Kathryn Grayson N...'` at conf 0.98 is the row
    today\'s durable record holds: two truncations of one person, so no arm of any
    ordering can produce a clean name and the pair must not be redirected.
    """
    both = {"canonical": "Kathryn Grayson Na...", "variant": "Kathryn Grayson N...",
            "action": "merge", "confidence": 0.98}
    assert ser.is_both_truncated_pair("Kathryn Grayson Na...",
                                      "Kathryn Grayson N...") is True
    assert ser.filter_both_truncated_proposals([both]) == []
    assert "withheld 1 both-names-truncated proposal(s)" in capsys.readouterr().out


def test_a_single_clipped_name_is_kept_and_the_two_count_lines_share_a_shape(capsys):
    """clauses 1-2 together — one clean side is a direction fix, never a withhold."""
    capsys.readouterr()
    one = {"canonical": "Eyal Bl...", "variant": "Eyal Bl", "action": "merge",
           "confidence": 0.95}
    both = {"canonical": "Kathryn Grayson Na...", "variant": "Kathryn Grayson N...",
            "action": "merge", "confidence": 0.98}
    assert ser.filter_both_truncated_proposals([one, both]) == [one], (
        "a pair with one clean name must survive the withhold")
    withheld_line = capsys.readouterr().out
    assert "withheld 1 both-names-truncated proposal(s)" in withheld_line
    assert ser.filter_artifact_proposals([{"canonical": "README.md",
                                           "variant": "README",
                                           "action": "merge"}]) == []
    artifact_line = capsys.readouterr().out
    assert "withheld 1 artifact-shaped proposal(s)" in artifact_line
    # One shape, one count slot, one trailing clause: only the class word differs.
    shape = r"withheld (\d+) [a-z-]+ proposal\(s\) from "
    assert re.search(shape, withheld_line), withheld_line
    assert re.search(shape, artifact_line), artifact_line
    assert re.search(shape, withheld_line).group(1) == "1"
    assert re.search(shape, artifact_line).group(1) == "1", (
        "a run that withheld one pair must not report two, in either line")


def test_a_both_clipped_pair_reaches_none_of_the_three_outputs(tmp_path):
    """clause 2 — dated run log, cumulative record and latest pointer alike.

    The filter runs BEFORE `emit_proposals`, which is the order `main()` uses, and
    the source is read below to pin it: a withhold sitting after the writer would
    let the row into all three files, and a test that only exercised the writer
    would still pass while the reviewer kept seeing clipped canonicals.
    """
    dated = tmp_path / "semantic-proposals-2026-12-02.jsonl"
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"
    both = {"canonical": "Kathryn Grayson Na...", "variant": "Kathryn Grayson N...",
            "action": "merge", "confidence": 0.98, "reason": "x", "evidence": {}}
    clean = {"canonical": "Nightly Reflection", "variant": "Nightly reflection",
             "action": "merge", "confidence": 0.95, "reason": "y", "evidence": {}}
    kept = ser.filter_both_truncated_proposals([both, clean])
    assert [r["canonical"] for r in kept] == ["Nightly Reflection"]
    counts = ser.emit_proposals(kept, run_log=dated, cumulative=cumulative,
                                latest=latest, now_iso="2026-12-02T12:00:00+00:00",
                                neighbors={})
    assert counts["run"] == 1
    for p in (dated, cumulative, latest):
        rows = [json.loads(l) for l in
                p.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert [r for r in rows if ser.is_both_truncated_pair(
            r["canonical"], r["variant"])] == [], p
        assert any(r["canonical"] == "Nightly Reflection" for r in rows), (
            f"{p.name}: the withhold took the clean row with it")
    src = Path(__file__).resolve().parents[1] / "scripts" / "memory" / \
        "semantic-entity-resolution.py"
    body = src.read_text(encoding="utf-8")
    assert (body.index("proposals = filter_artifact_proposals(proposals)")
            < body.index("proposals = filter_both_truncated_proposals(proposals)")
            < body.index("counts = emit_proposals(proposals")), (
        "the withhold must sit between the artifact filter and the writer")


def test_the_sweep_reads_back_exactly_the_direction_the_emitter_wrote(tmp_path, monkeypatch):
    """clauses 1-2 across the process seam: #67 writes, the sweep reads, nothing else joins them.

    The gap the review named is that both fixes live in #67's process, while the merge a
    person approves is built by `entity-resolution-sweep.py`, which reaches this run only
    through `semantic-proposals-latest.jsonl`: `load_semantic_proposals` reads that file
    and `surface_semantic_proposals` puts the rows into `plan["semantic_proposals"]`
    verbatim. A withhold that ran only over the emitter's own return value, or a direction
    fix that did not survive the JSON round-trip, would keep every node above green while
    the sweep went on being handed `'Eyal Bl...' <- 'Eyal Bl'` — the row whose approval is
    a rename of a real person to a clip of them. So this writes through the real emitter
    and reads back through the real loader, and asserts what the downstream reviewer is
    actually handed: no row whose `canonical` is a clip, and no both-clipped row at all.
    """
    # Pinned to the shape the live tree had on 2026-12-02, where the clip OUTSCORED
    # its clean name 7 fact files to 3 and that is what put it in `canonical`: without
    # this the pair below is decided by a tie-break and the node would not be crossing
    # the seam under clause 1's hard case.
    monkeypatch.setattr(ser, "count_facts",
                        lambda e: 7 if e == "Eyal Bl..." else 3)
    monkeypatch.setattr(ser, "entity_degree", lambda e, n: 0)
    dated = tmp_path / "semantic-proposals-2026-12-02.jsonl"
    cumulative = tmp_path / "semantic-proposals-cumulative.jsonl"
    latest = tmp_path / "semantic-proposals-latest.jsonl"   # the one name the sweep reads
    rows = [
        # as 2026-12-02 emitted them: the clip in `canonical`, guard_reason and
        # review_flag both null — and one pair with no clean name to be found.
        {"canonical": "Eyal Bl...", "variant": "Eyal Bl", "action": "merge",
         "confidence": 0.95, "reason": "r", "evidence": {}},
        {"canonical": "Kathryn Grayson Na...", "variant": "Kathryn Grayson N...",
         "action": "merge", "confidence": 0.98, "reason": "r", "evidence": {}},
        {"canonical": "Nightly Reflection", "variant": "Nightly reflection",
         "action": "merge", "confidence": 0.99, "reason": "r", "evidence": {}},
    ]
    directed = []
    for r in rows:      # main()'s order: the direction fix, then the withhold, then write
        canon, variant = ser.pick_canonical(r["canonical"], r["variant"], {})
        directed.append({**r, "canonical": canon, "variant": variant})
    kept = ser.filter_both_truncated_proposals(directed)
    ser.emit_proposals(kept, run_log=dated, cumulative=cumulative, latest=latest,
                       now_iso="2026-12-02T12:00:00+00:00", neighbors={})

    seen = sweep.load_semantic_proposals(tmp_path)
    # Sorted by confidence, and every pair landed the right way round: the clean name
    # first, the clip second, in the file the sweep will merge FROM.
    assert [(r["canonical"], r["variant"]) for r in seen] == [
        ("Nightly Reflection", "Nightly reflection"),
        ("Eyal Bl", "Eyal Bl...")], seen
    assert [r for r in seen
            if ser.is_ellipsis_truncated_name(r["canonical"])] == [], seen
    assert [r for r in seen
            if ser.is_both_truncated_pair(r["canonical"], r["variant"])] == [], seen

    # The same rows the plan a person reads is built from, not just the loader's list.
    surfaced, never = sweep.surface_semantic_proposals(
        tmp_path, seen_path=tmp_path / "seen.jsonl", now="2026-12-02T12:00:00+00:00")
    assert never == 2, "both rows are new to the sweep, so both are surfaced"
    assert [(r["canonical"], r["variant"]) for r in surfaced] == [
        ("Nightly Reflection", "Nightly reflection"),
        ("Eyal Bl", "Eyal Bl...")], surfaced


def test_the_sweep_s_cluster_path_never_receives_a_clipped_name():
    """The other half of the named seam: the sweep merges from its OWN picker too.

    `entity-resolution-sweep.py` has a second `pick_canonical` (`:300`, the
    degree/existing-dir/slug/length ordering used by `build_plan`), and it contains no
    name-shape test either. Handed the live pair directly it answers the CLIP:
    `Safia Abd...` is 12 characters and its completion `Safia Abdalla` is 13, so the
    shorter-name arm picks the truncation — the witness is the assert below, not an
    argument. What keeps the sweep's own merges clean is not its ordering but the line
    above the clustering, `if not looks_like_junk_entity(e)`, which drops every clipped
    name from the candidate set before any picker runs. That exclusion is therefore
    load-bearing for clause 1 as well, and this node pins it on the plan itself: edges
    that name three clipped entities produce a plan whose entity list carries none of
    them.

    Deliberately NOT changed here: re-ordering the sweep's picker would be a second
    name-shape rewrite in the same diff, wider than any #4782 clause asks for, and it
    would leave the exclusion unguarded for every other caller. Recorded on the item.
    """
    edges = [
        {"source": "Safia Abd...", "target": "Safia Abdalla",
         "type": "related_to", "active": True},
        {"source": "Eyal Bl...", "target": "Eyal Bl",
         "type": "related_to", "active": True},
        {"source": "Kay Malco...", "target": "Kay Malcolm",
         "type": "related_to", "active": True},
        {"source": "Safia Abdalla", "target": "Nightly Reflection",
         "type": "related_to", "active": True},
    ]
    existing = {"Safia Abd...", "Safia Abdalla", "Eyal Bl...", "Eyal Bl",
                "Kay Malco...", "Kay Malcolm", "Nightly Reflection"}
    assert sweep.pick_canonical(["Safia Abd...", "Safia Abdalla"], {}, existing) == (
        "Safia Abd..."), ("witness: the sweep's picker is not the guard — its "
                          "shorter-name arm prefers the 12-char clip to the 13-char name")
    plan = sweep.build_plan(edges, existing)
    assert sorted(plan["all_entities"]) == [
        "Eyal Bl", "Kay Malcolm", "Nightly Reflection", "Safia Abdalla"], (
        "a clipped name reached the sweep's clustering, where its picker would keep it")
    assert [n for n in plan["all_entities"]
            if ser.is_ellipsis_truncated_name(n)] == []
    assert [m for m in (plan["safe_merges"] or [])
            if ser.is_ellipsis_truncated_name(str(m))] == []


# ---------------------------------------------------------------------------
# #5054 — a durable merge row whose canonical exists in NO store at all.
#
# The six rows are the live 2026-12-09 record's, names verbatim: their `canonical`
# has neither a directory under VAULT_FACTS_ROOT nor one live `facts_idx` row (the
# clipped directories were removed by #4966's apply), while five of the six
# `variant` halves are live and retrieval-serving. The pair `Kathryn Grayson Na...
# <- Kathryn Grayson N...` has both halves dead and is kept in every fixture here,
# because a row whose BOTH halves are gone is still a row the reviewer is being
# asked to approve.
# ---------------------------------------------------------------------------

GHOST_PAIRS = [
    ("Eyal Bl...", "Eyal Bl"),
    ("Kay Malco...", "Kay Malco"),
    ("Krishna Prasad S...", "Krishna Prasad S"),
    ("Matt Dai...", "Matt Dai"),
    ("Safia Abda...", "Safia Abda"),
    ("Kathryn Grayson Na...", "Kathryn Grayson N..."),
]

# The two clipped-VARIANT rows the live record also carries. Their canonical is
# live, so #5054's triage rules them OUT of scope: the harm this item fixes runs
# from a live name onto a dead one, and labelling these would be a second
# decision on rows nobody is being asked to approve.
CLIPPED_VARIANT_PAIRS = [("Vlad Luz", "Vlad Luz..."), ("Dmitry P", "Dmitry P...")]


def _fact_doc(entity: str, n: int) -> str:
    """One fact file in the shape `facts_idx` parses (the shape the junk-merge
    suite's fixture copies from a real fact file, read 2026-12-02): a `type: facts`
    document whose `facts:` list and body both name the entity.

    Carried in shape rather than approximated because a file the parser rejects
    indexes as ZERO rows, and a zero-row fixture would make every canonical look
    like a ghost — the exact failure this pass refuses to infer from.
    """
    return (f"---\ntype: facts\nentity: {entity}\ncategory: state\nfacts:\n"
            f"- entity: {entity}\n  fact: Fact {n} about {entity}.\n"
            f"  confidence: 0.9\n  category: state\n  provenance: EXTRACTED\n"
            f"  source_doc: projects/lloyd/test-{n}.md\n  id: fact-{n:03d}\n---\n\n"
            f"# {entity} - State\n\n**Entity:** {entity}\n**Category:** state\n\n"
            f"## Facts\n\n### fact-{n:03d}\n\n"
            f"**Fact:** Fact {n} about {entity}.\n")


def _ghost_ground(tmp_path, *, live_names, index=True):
    """A facts root holding `live_names` (one fact file each) and NO clipped name.

    Returns `(root, store)`. The store is a throwaway `KGStore` reindexed over that
    root, which is what makes the fixture honest rather than a mock: the predicate
    asks the same `facts_idx.count(entity=..., active_only=True)` question the
    item's proving command asks, over bytes this test wrote. `index=False` leaves
    the store EMPTY — the not-yet-indexed state that must refuse the whole pass.
    """
    from app.kg_store import KGStore
    root = tmp_path / "facts"
    for name in live_names:
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}-state.md").write_text(_fact_doc(name, 1), encoding="utf-8")
    store = KGStore(tmp_path / "kg.sqlite")
    if index:
        store.facts_idx.reindex(list(root.rglob("*.md")), root=root)
    return root, store


def _ghost_rows(pairs, first_seen="2026-12-02T00:00:00+00:00"):
    return [_stored_row(c, v, first_seen) for c, v in pairs]


def test_a_durable_row_whose_canonical_exists_in_no_store_is_labelled_though_the_guard_says_ok(
        tmp_path):
    """Clause 1: the label fires on the rows `merge_allowed` passes, not on its verdict.

    The predicate is INDEPENDENT of the existing guard, and the reason is arithmetic,
    not opinion: `merge_allowed` takes `variant_facts = min(facts_a, facts_b)`, so the
    ghost's 0 wins the `min()` and the `variant_too_many_facts` cap of 3 is compared
    against 0. Asserted HERE, on the same six pairs, before the label is asked for —
    a fix that only re-ran the guard could never fire on exactly the rows it is for.

    The scope is the canonical half only. `Vlad Luz <- Vlad Luz...` and `Dmitry P <-
    Dmitry P...` have a live canonical and a dead clipped variant, and stay unlabelled:
    widening to both halves would relabel 2 rows no reviewer is being asked about.
    """
    live_variants = [v for _, v in GHOST_PAIRS if v != "Kathryn Grayson N..."]
    live_variants += [c for c, _ in CLIPPED_VARIANT_PAIRS]
    root, store = _ghost_ground(tmp_path, live_names=live_variants)

    # The guard is blind, on every one of the six. Measured, not assumed.
    for canonical, variant in GHOST_PAIRS:
        assert ser.merge_allowed(canonical, variant, {}) == (True, "ok"), (
            f"{canonical} <- {variant} no longer passes the guard, so this node is "
            "no longer pinning the blindness the label exists to cover")

    rows = _ghost_rows(GHOST_PAIRS) + _ghost_rows(CLIPPED_VARIANT_PAIRS)
    control = _stored_row("Nightly Reflection", "Nightly Reflections", "2026-12-02T00:00:00+00:00")
    (root / control["canonical"]).mkdir(parents=True, exist_ok=True)
    ((root / control["canonical"]) / "Nightly Reflection-state.md").write_text(
        _fact_doc(control["canonical"], 1), encoding="utf-8")
    store.facts_idx.reindex(list(root.rglob("*.md")), root=root)
    rows.append(control)

    labelled = ser.label_unreachable_canonicals(rows, root=root, store=store)

    by_pair = {(r["canonical"], r["variant"]): r for r in rows}
    assert labelled == 6, f"expected the 6 dangling rows, got {labelled}"
    for canonical, variant in GHOST_PAIRS:
        assert by_pair[(canonical, variant)]["stale_guard_reason"] == (
            "canonical_unreachable"), by_pair[(canonical, variant)]
    for canonical, variant in CLIPPED_VARIANT_PAIRS:
        assert not by_pair[(canonical, variant)].get("stale_guard_reason"), (
            f"{canonical} <- {variant} is the clipped-VARIANT class, ruled out of "
            "scope: its canonical is live, so nothing is dangling")
    assert not control.get("stale_guard_reason"), (
        "a row whose canonical has a directory and live index rows was labelled")

    # An EMPTY index is not evidence of absence: `facts_idx` is derived and always
    # rebuildable, so measuring against one would answer 0 for every name and label
    # the whole record. This is #3758's failure inverted, and the pass refuses it.
    _, empty = _ghost_ground(tmp_path / "fresh", live_names=live_variants, index=False)
    assert empty.facts_idx.count() == 0, "the fixture must be the un-indexed state"
    fresh_rows = _ghost_rows(GHOST_PAIRS)
    assert ser.label_unreachable_canonicals(fresh_rows, root=root, store=empty) == 0, (
        "an un-indexed store let the pass label rows off an absence it never measured")
    assert not any(r.get("stale_guard_reason") for r in fresh_rows), fresh_rows


def test_the_unreachable_label_moves_no_field_and_keeps_every_row(tmp_path, monkeypatch):
    """Clause 2: labelling only — the row survives and exactly one field moves.

    Driven through `emit_proposals`, the write that replaces the durable record, and
    read back through the sweep's real loader so the assertion is on the file a human
    approves merges from. Every field #4567/#1894 protects is compared against the
    value the row was seeded with, which is the only way to show the label did not
    "helpfully" downgrade an action or refresh a date.
    """
    live_variants = [v for _, v in GHOST_PAIRS if v != "Kathryn Grayson N..."]
    root, store = _ghost_ground(tmp_path, live_names=live_variants)
    dated, cumulative, latest = _paths(tmp_path)
    seeded = _ghost_rows(GHOST_PAIRS)
    _seed_record(cumulative, seeded)

    monkeypatch.setattr(ser, "FACTS_ROOT", root)
    monkeypatch.setattr(ser, "_kg_store", lambda: store)
    marks = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest,
        now_iso="2099-01-01T00:00:00+00:00")

    rows = sweep.load_semantic_proposals(tmp_path)
    assert len(rows) == len(seeded) + 1, (
        f"the durable record must keep all {len(seeded)} seeded rows plus this run's; "
        f"the loader returned {len(rows)} — labelling is not deleting")
    by_pair = {(r["canonical"], r["variant"]): r for r in rows}
    for pre in seeded:
        post = by_pair[(pre["canonical"], pre["variant"])]
        assert post["stale_guard_reason"] == "canonical_unreachable", post
        for field in ("action", "verdict", "confidence", "guard_reason",
                      "first_seen_at", "last_seen_at", "reason", "canonical", "variant"):
            assert post[field] == pre[field], (
                f"{field} moved from {pre[field]!r} to {post[field]!r} on "
                f"{post['canonical']} <- {post['variant']}: the label writes a reason, "
                "it does not re-judge the pair")
    assert marks["unreachable_canonical_rows"] == 6, marks


def test_the_run_report_counts_unreachable_rows_apart_and_is_quiet_at_zero(
        tmp_path, monkeypatch, capsys):
    """Clause 3: its own figure, never folded into `outgrown_merge_rows`, silent at 0.

    The two numbers answer different questions — how many verdicts the store's growth
    moved, versus how many rows the reviewer is being shown that no apply can carry
    out — so this asserts the real pass's field values first (`unreachable_canonical_rows`
    6 while `outgrown_merge_rows` stays 0, because not one row's action moved) and then
    the text an operator reads. The printed section is driven on a run whose pass is
    stubbed to 2 rather than on the real 6, because the report block lives in `main` and
    `main` generates candidates before it prints: driving the whole run for a print
    format would need a candidate pool and a store to scan. What the stub stands in for
    is a number, and what the node reads is the header's wording, the padded count line,
    and the section's ABSENCE on the next run — the same silence contract
    `test_the_run_report_counts_the_outgrown_rows_and_is_quiet_at_zero` holds for the
    figure beside it.
    """
    live_variants = [v for _, v in GHOST_PAIRS if v != "Kathryn Grayson N..."]
    root, store = _ghost_ground(tmp_path, live_names=live_variants)
    dated, cumulative, latest = _paths(tmp_path)
    _seed_record(cumulative, _ghost_rows(GHOST_PAIRS))
    monkeypatch.setattr(ser, "FACTS_ROOT", root)
    monkeypatch.setattr(ser, "_kg_store", lambda: store)
    marks = ser.emit_proposals(
        [_proposal("Qwen3-TTS", "qwen 3 tts", 0.9, action="alias_only")],
        run_log=dated, cumulative=cumulative, latest=latest,
        now_iso="2099-01-01T00:00:00+00:00")
    assert marks["unreachable_canonical_rows"] == 6, marks
    assert marks["outgrown_merge_rows"] == 0, (
        "the two figures were merged: not one row's action moved here, which is the "
        "difference the report exists to keep visible")

    monkeypatch.setattr(ser, "label_unreachable_canonicals",
                        lambda rows, *a, **k: 2)
    _seed_record(cumulative, _ghost_rows(GHOST_PAIRS))
    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    out = capsys.readouterr().out
    assert "canonical_unreachable" in out, (
        "the run report never named the class an operator has to act on\n" + out)
    assert "2" in out.split("canonical_unreachable")[1][:12], (
        "the section printed without the count beside its reason\n" + out)

    monkeypatch.setattr(ser, "label_unreachable_canonicals",
                        lambda rows, *a, **k: 0)
    _seed_record(cumulative, _ghost_rows(GHOST_PAIRS))
    _drive_main(tmp_path, monkeypatch, ["--limit", "1"])
    assert "canonical_unreachable" not in capsys.readouterr().out, (
        "a line printed on every run is decor; the pass reports on the day it acts")


def test_the_sweep_plan_line_omits_a_labelled_row_the_loader_still_returns(tmp_path, capsys):
    """Clause 4: #48's review count stops counting the row, and the reason stays readable.

    The omission is on the CONSUMER, not in `load_semantic_proposals`: a loader that
    dropped the rows would make a 231-row record read as 225 and hide why. Three
    fixtures pin the boundary, because each one fails for a different wrong fix:

    - the labelled row is omitted from the returned proposals AND from the count;
    - a row labelled with a DIFFERENT value (`variant_too_many_facts`, which #3758
      writes into the same field without marking a row unreviewable) is still shown —
      filtering on the FIELD would silently hide every guard-downgraded row;
    - the omission is said on the line, because a count that drops from 3 to 2 with no
      reason printed is indistinguishable from a record that lost a row;
    - and the omitted pair is never written to the seen-ledger, which is the only
      record of what the plan has shown — booking a row as surfaced that it then
      refuses to show would make a later un-labeling unrecoverable.
    """
    out_dir = tmp_path
    rows = [
        {"canonical": "Eyal Bl...", "variant": "Eyal Bl", "action": "merge",
         "verdict": "same", "confidence": 0.95, "reason": "seed",
         "guard_reason": None, "review_flag": None,
         "stale_guard_reason": "canonical_unreachable",
         "first_seen_at": "2026-12-02T00:00:00+00:00",
         "last_seen_at": "2026-12-02T00:00:00+00:00"},
        {"canonical": "Qwen3-TTS", "variant": "qwen 3 tts", "action": "alias_only",
         "verdict": "same", "confidence": 0.90, "reason": "seed",
         "guard_reason": None, "review_flag": None, "stale_guard_reason": None,
         "first_seen_at": "2026-11-01T00:00:00+00:00",
         "last_seen_at": "2026-11-01T00:00:00+00:00"},
        {"canonical": "Best-of", "variant": "Best-of-N", "action": "alias_only",
         "verdict": "same", "confidence": 0.80, "reason": "seed",
         "guard_reason": "variant_too_many_facts", "review_flag": None,
         "stale_guard_reason": "variant_too_many_facts",
         "first_seen_at": "2026-10-21T00:00:00+00:00",
         "last_seen_at": "2026-10-21T00:00:00+00:00"},
    ]
    (out_dir / "semantic-proposals-latest.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    loaded = sweep.load_semantic_proposals(out_dir)
    assert len(loaded) == 3, (
        "the loader must still return every row in the record; the omission belongs "
        "on the review count, not on the file read")

    seen = out_dir / sweep.SEEN_PROPOSALS_NAME
    proposals, never = sweep.surface_semantic_proposals(out_dir, seen)

    assert ("Eyal Bl...", "Eyal Bl") not in [(r["canonical"], r["variant"])
                                             for r in proposals], proposals
    assert ("Best-of", "Best-of-N") in [(r["canonical"], r["variant"])
                                        for r in proposals], (
        "a row labelled by #3758's own guard reason is reviewable work; filtering on "
        "the field rather than on its VALUE would hide it")

    printed = capsys.readouterr().out
    assert "2 pairs awaiting review, 2 never evaluated, 1 row(s) not shown" in printed, (
        "the plan line dropped a row without saying so, which reads as a record that "
        "lost one\n" + printed)
    assert "canonical_unreachable" in printed, printed
    assert sweep.load_seen_proposals(seen) == {("Qwen3-TTS", "qwen 3 tts"),
                                               ("Best-of", "Best-of-N")}, (
        "the omitted pair was booked as surfaced, so un-labelling it later could never "
        "bring it back")

    # A record that is ENTIRELY labelled rows must still print the prefix at 0: an
    # empty plan line would read as an empty record, the one claim this line has to
    # be able to distinguish.
    (out_dir / "semantic-proposals-latest.jsonl").write_text(
        json.dumps(rows[0]) + "\n", encoding="utf-8")
    seen.unlink()
    proposals, never = sweep.surface_semantic_proposals(out_dir, seen)
    printed = capsys.readouterr().out
    assert proposals == [] and never == 0
    assert "0 pairs awaiting review, 0 never evaluated, 1 row(s) not shown" in printed, (
        "a fully-labelled record printed the silent line, hiding that 1 row exists\n"
        + printed)


# ---------------------------------------------------------------------------
# #5248: an abstention verdict survives the nightly rewrite of its definition
#
# The weekly #67 run spent 1,113 LLM calls on 2026-12-16, and `attribute_miss`
# attributed 922 of them (84 %) to a definition line that only moved wording.
# Of those 922 the stored verdict was `related` 621 / `distinct` 223 / `same` 78
# — and only `same` can ever become a proposal row, so 844 of the re-judges
# bought a rewording and nothing else. The fix serves the two abstentions from
# the stale-key record and keeps sending a stale `same` back to the judge,
# because `same` is the verdict #728's key existed to re-examine.
# ---------------------------------------------------------------------------

STALE_DEF = "the definition this verdict was judged under last week"
NEW_DEF = "what the nightly extractor rewrote that definition into"


def _stale_record(a: str, b: str, verdict: str, *, da: str = STALE_DEF,
                  db: str = STALE_DEF, confidence: float = 0.99) -> dict:
    """A verdict record as written under definitions `da`/`db` (the OLD text).

    Shaped like a real cache row: `key` from `_cache_key`, and both sides'
    definition hashes, which is what lets a later run say the definition moved.
    """
    return {"key": ser._cache_key(a, b, da, db), "a": a, "b": b,
            "def_a": ser.definition_hash(da), "def_b": ser.definition_hash(db),
            "judged_at": "2026-12-09T04:00:00+00:00", "verdict": verdict,
            "confidence": confidence, "reason": "judged last week"}


INTEL, INTEL_V = "intel-pipeline-config", "intel-agent-pipeline-config"
QWEN, QWEN_V = "qwen3-tts-voice", "qwen3-tts-voice cloning"


def _no_live_compaction(monkeypatch):
    """Keep a driven run off the LIVE verdict cache and its `.bak` rotation.

    `main` calls `compact_verdict_cache()` with no argument, and the default is
    bound at def time to the real VERDICT_CACHE, so an unpatched driven run
    rewrites the live store and rotates its backups. Not what these tests are
    measuring, and it would prune the snapshot the skill's re-measure block
    reads.
    """
    monkeypatch.setattr(ser, "compact_verdict_cache",
                        lambda *a, **k: {"kept": 0, "dropped": 0, "backup": None})


def test_a_stale_related_or_distinct_verdict_is_served_without_a_judge_call(
        tmp_path, monkeypatch, capsys):
    """#5248 clause 1 + 2: an abstention verdict is reused across a reword.

    Both pairs above the --min-score floor hold a prior verdict whose stored
    definition hash differs from the current one. Neither verdict can produce a
    proposal row, so the run must serve them and spend no call, and it must say
    how many it served on both the record and the summary line.
    """
    _no_live_compaction(monkeypatch)
    recs = [_stale_record(INTEL, INTEL_V, "related"),
            _stale_record(QWEN, QWEN_V, "distinct")]
    judged = _drive_main(tmp_path, monkeypatch,
                         ["--limit", "10", "--min-score", "3.0"],
                         cache={r["key"]: r for r in recs},
                         definition=lambda entity: NEW_DEF)
    assert judged == [], "a related/distinct pair was re-judged after a reword"

    out = capsys.readouterr().out
    summary = [l for l in out.splitlines() if l.startswith("[summary]")]
    assert len(summary) == 1, out
    assert "newly_judged=0" in summary[0], summary[0]
    assert "reused_definition_changed=2" in summary[0], summary[0]
    # Both sides moved, so the reuse classes carry the same label `attribute_miss`
    # gives them — reported as reused instead of as a miss to be paid for.
    assert "reused across a definition change by reason: {'both_changed': 2}" in out, out

    rows = [json.loads(l) for l in
            (tmp_path / "judgments.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 2, rows
    assert all(r["reused_definition_changed"] is True for r in rows), rows
    assert all(r["cached"] is True for r in rows), rows
    assert all(r["verdict"] in ("related", "distinct") for r in rows), rows


def test_a_served_verdict_is_counted_by_which_side_of_the_pair_moved(
        tmp_path, monkeypatch, capsys):
    """#5248 clause 2: the count is the four-way split, not a lump.

    One record is stored with side A's hash already equal to the current
    definition and only side B's moved, so the reuse line must say `b_changed`
    for that pair — the same attribution `attribute_miss` gives a re-judged
    miss, from the same real hashes.
    """
    _no_live_compaction(monkeypatch)
    recs = [_stale_record(INTEL, INTEL_V, "related", da=NEW_DEF, db=STALE_DEF),
            _stale_record(QWEN, QWEN_V, "related")]
    judged = _drive_main(tmp_path, monkeypatch,
                         ["--limit", "10", "--min-score", "3.0"],
                         cache={r["key"]: r for r in recs},
                         definition=lambda entity: NEW_DEF)
    assert judged == []
    out = capsys.readouterr().out
    m = re.search(r"reused across a definition change by reason: (\{[^}]*\})", out)
    assert m, out
    counts = ast.literal_eval(m.group(1))
    # Which of `a_changed`/`b_changed` the one-sided pair gets depends on which
    # name candidate generation puts in the row's `a` slot (`intel-agent-
    # pipeline-config` sorts first), so the label is asserted as one-sided rather
    # than by name. What cannot pass this test is `{'both_changed': 2}` — the
    # shape every class collapses into when the hashes handed to `attribute_miss`
    # are not the real ones, which is the defect this clause is about.
    assert counts.get("both_changed") == 1, counts
    assert set(counts) in ({"both_changed", "a_changed"}, {"both_changed", "b_changed"}), counts
    assert sum(counts.values()) == 2, counts
    assert "reused_definition_changed=2" in out, out


def test_a_stale_same_verdict_goes_back_to_the_judge_queue(
        tmp_path, monkeypatch, capsys):
    """#5248 clause 3: `same` is never served across a definition change.

    The stored `same` here is at confidence 0.99 — well over the merge threshold
    — so if it were served the run would emit a merge proposal for a verdict that
    predates a substantive rewrite of the definition it was judged under. The
    fresh judgment answers 0.93, so the proposal row's confidence identifies
    which judging produced it. A pre-#728 record with no hashes is judged too:
    with no hashes there is no evidence the definition did NOT move.
    """
    _no_live_compaction(monkeypatch)
    stale_same = _stale_record(INTEL, INTEL_V, "same", confidence=0.99)
    legacy = {"key": "raw-text-key-from-before-728", "a": QWEN, "b": QWEN_V,
              "judged_at": "2026-09-01T04:00:00+00:00", "verdict": "distinct",
              "confidence": 0.9, "reason": "no definition hashes on this row"}
    judged = _drive_main(tmp_path, monkeypatch,
                         ["--limit", "10", "--min-score", "3.0"],
                         cache={stale_same["key"]: stale_same, legacy["key"]: legacy},
                         definition=lambda entity: NEW_DEF, confidence=0.93)
    assert judged == [INTEL_PAIR, QWEN_PAIR], \
        "a stale `same` and a hash-less record were both served instead of re-judged"

    out = capsys.readouterr().out
    assert "reused_definition_changed=0" in out, out
    assert "cache misses by reason:" in out, out
    proposals = [json.loads(l) for l in
                 (tmp_path / "semantic-proposals-2099-01-01.jsonl").read_text().splitlines()
                 if l.strip()]
    intel = [p for p in proposals if p["canonical"] == "intel-pipeline-config"]
    assert intel, proposals
    assert all(p["confidence"] == 0.93 for p in intel), \
        "the proposal row carries the stale 0.99 verdict, not the fresh judgment"
    assert not any("reused_definition_changed" in p for p in proposals), proposals


def test_an_exact_key_hit_is_still_served_and_is_not_counted_as_a_reuse(
        tmp_path, monkeypatch, capsys):
    """#5248 clause 1 must not cost the #728 hit path anything.

    The definitions are unchanged, so the key matches and the pair is served as
    it has been since #728: no call, and `reused_definition_changed=0` — the new
    field counts only verdicts served across a definition change.
    """
    _no_live_compaction(monkeypatch)
    rec = _stale_record(INTEL, INTEL_V, "related", da=NEW_DEF, db=NEW_DEF)
    judged = _drive_main(tmp_path, monkeypatch, ["--limit", "10", "--min-score", "3.0"],
                         cache={rec["key"]: rec}, definition=lambda entity: NEW_DEF)
    # Only the cached pair is free; the other pair above the floor was never
    # judged and is still paid for, so the hit path costs nothing new.
    assert judged == [QWEN_PAIR]
    out = capsys.readouterr().out
    assert "reused_definition_changed=0" in out, out
    assert "newly_judged=1" in out, out
    assert "from_cache=1" in out, out


def test_the_miss_report_reads_a_named_cache_snapshot(tmp_path, monkeypatch, capsys):
    """#5248 clause 4: the churn reading survives the run that consumed it.

    The published re-measure block read the LIVE cache, so every re-run after a
    run printed zero, and it passed `''` for both hashes, which makes
    `a_changed`/`b_changed` unreachable in `attribute_miss` — its only reachable
    labels were `new_pair`, `pre_728_record` and `both_changed`. Here the report
    is pointed at a named `.bak` snapshot while a deliberately different cache
    stands at the live path, and the split comes from real hashes, so a
    one-sided move is labelled as one.
    """
    monkeypatch.setattr(ser, "PIPELINE_ROOT", tmp_path)
    monkeypatch.setattr(ser, "VERDICT_CACHE", tmp_path / "live-cache.jsonl")
    monkeypatch.setattr(ser, "_definition", lambda entity: NEW_DEF)
    monkeypatch.setattr(ser, "judge_pair",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("the miss report must not call the judge")))

    snap = tmp_path / "semantic-verdicts-pairs.jsonl.20261216T112727Z.bak"
    recs = [_stale_record(INTEL, INTEL_V, "related", da=NEW_DEF, db=STALE_DEF),
            _stale_record(QWEN, QWEN_V, "same")]
    snap.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    # The live cache holds an exact-key hit for BOTH of those pairs: a report
    # that read it would print `would judge 0` with no reuse at all, which is
    # exactly how the shipped block came back empty after every run.
    live = [_stale_record(INTEL, INTEL_V, "related", da=NEW_DEF, db=NEW_DEF),
            _stale_record(QWEN, QWEN_V, "same", da=NEW_DEF, db=NEW_DEF)]
    (tmp_path / "live-cache.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in live), encoding="utf-8")

    pool = tmp_path / "candidates.jsonl"
    pool.write_text("".join(json.dumps({"a": a, "b": b, "score": s}) + "\n"
                            for a, b, s in [(INTEL, INTEL_V, 5.2), (QWEN, QWEN_V, 3.25),
                                            ("kg-store", "kg-store-replica", 4.1),
                                            ("knowledge-library", "knowledge-library.md", 5.2)]),
                    encoding="utf-8")

    argv = ["semantic-entity-resolution.py", "--miss-report",
            "--from-candidates", str(pool),
            "--cache-snapshot", str(snap), "--min-score", "3.0"]
    monkeypatch.setattr(sys, "argv", argv)
    assert ser.main() == 0
    out = capsys.readouterr().out
    # Four-way labels from real hashes: the snapshot's `same` pair moved on both
    # sides and must still be paid for, the never-judged pair is a `new_pair`, and
    # only one side of the `related` pair moved.
    assert "would judge 2: {'both_changed': 1, 'new_pair': 1}" in out, out
    assert "reused across a definition change 1: {'b_changed': 1}" in out, out
    assert "1 artifact-named" in out, out
    assert "4 candidates at or above min_score=3.0" in out, out


def test_the_published_re_measure_block_is_the_snapshot_form(capsys):
    """#5248 clause 5: the block the weekly run copies must actually measure.

    The block that shipped on 2026-12-16 read the live cache and passed `''` for
    both hashes, so after a run it printed zero and it could never print the
    `a_changed`/`b_changed` split quoted beneath it. Both defects are pinned
    shut: the block names the snapshot flag, and the broken call shape is gone.
    """
    history = VAULT_SKILL.parent / "measured-history.md"
    assert history.exists(), f"{history} is absent; clause 5 is a claim about that file"
    text = history.read_text(encoding="utf-8")
    assert "--miss-report" in text, "the block is not the offline miss report any more"
    assert "--cache-snapshot" in text, "the block does not read a named cache snapshot"
    assert "attribute_miss" not in text, (
        "the block still calls attribute_miss by hand: passing it empty hashes is "
        "what made the four-way split unreachable")
    # The quoted expected output is the report's own `[miss-report]` lines, and it
    # has to be the figure the fix produces — the shipped block quoted
    # `1093 need judging`, which is the number the fix exists to stop.
    marker = text.find("Expected output")
    assert marker != -1, "the block quotes no expected output"
    quoted = [l.strip() for l in text[marker:].splitlines()
              if l.strip().startswith("[miss-report]")]
    assert len(quoted) >= 3, f"expected-output quote is {quoted!r}"
    assert any("would judge" in l for l in quoted), quoted
    assert any("reused across a definition change" in l for l in quoted), quoted
    assert not any("need judging" in l for l in quoted), quoted


def test_an_unbounded_slice_serves_the_same_pairs_from_the_judgment_loop(
        tmp_path, monkeypatch, capsys):
    """#5248 clause 1, other edge: the loop, not selection, applies the rule too.

    Without `--limit` there is no budget to protect, so `select_candidates` does
    not consult the cache at all and every eligible pair reaches the loop. The
    reuse must happen there rather than turn into 1,113 calls, which is why both
    call sites read the one predicate instead of each holding its own rule.
    """
    _no_live_compaction(monkeypatch)
    recs = [_stale_record(INTEL, INTEL_V, "related"),
            _stale_record(QWEN, QWEN_V, "distinct")]
    judged = _drive_main(tmp_path, monkeypatch, ["--min-score", "3.0"],
                         cache={r["key"]: r for r in recs},
                         definition=lambda entity: NEW_DEF)
    assert judged == [], "an unbounded slice re-judged pairs it already held"
    out = capsys.readouterr().out
    assert "reused_definition_changed=2" in out, out
    assert "newly_judged=0" in out, out
    assert "from_cache=2" in out, out
    rows = [json.loads(l) for l in
            (tmp_path / "judgments.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 2 and all(r.get("reused_definition_changed") is True for r in rows), rows
