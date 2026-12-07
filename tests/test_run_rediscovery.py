"""#4969 clause 4: Arm A answers hit/no-hit by hash then normalized text, and the
deepest hit is published as a generation gap.

Three properties are pinned, and the third is the one that keeps the instrument
honest. Two stages must fire in their own order - a byte-identical re-run at the
hash, a reflowed re-run only at the normalization. A reworded sibling must *miss*,
because Arm A that "found" the disguised case would be a false positive at scale,
and the whole reason a judge arm is proposed next is that the deterministic
operator cannot see it: the paper's cosine-family incumbent peaked at 0.54 and
scored exactly zero on that regime. And a hit must carry how far back the ancestor
was, since "we repeat ourselves at depth 7" and "the nightly rewrote its own last
output" are different findings that a bare share conflates.
"""

from __future__ import annotations

import json
from pathlib import Path

from app import run_provenance as rp
from app import run_rediscovery as rr

REPO_ROOT = Path(__file__).resolve().parents[1]

BODY_A = "# Failure patterns\n\nSilent success is the worst failure.\n"
# Same words, reflowed: different bytes, identical normalized text.
BODY_A_REFLOWED = "# failure patterns\n\n\nsilent   success is the worst failure.\n"
# Same subject, reworded and re-pathed: the disguised regime, which Arm A must miss.
BODY_DISGUISED = "# How good systems die\n\nThe nastiest outage is the one that reports OK.\n"


def _artifact(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / "vault" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _record(tmp_path: Path, *, run_id: str, name: str, text: str, completed_at: str,
            tokens_in: int = 100, tokens_out: int = 10, cost_usd: float = 0.0,
            priced_rows: int = 0) -> dict:
    """A provenance record built the way the extractor builds one: file on disk,
    hashes off it, price as `usage.db` gave it.

    Going through `artifact_fingerprints` rather than handing the detector hashes
    invented in the test is the point - stage two only earns its keep if the
    normalization that produced the digest is the same code the report is computed
    with. `priced_rows` defaults to 0 because that is the live shape: every row in
    `usage.db` carries `cost_usd = 0` as at 2026-12-07.
    """
    path = _artifact(tmp_path, name, text)
    return {"run_id": run_id, "source": "youtube-digest", "completed_at": completed_at,
            "produced_ref": str(path), "produced_ref_state": rp.STATE_NAMED,
            "parent_refs": [], "cited_refs": [],
            **rp.artifact_fingerprints(str(path)),
            "tokens_in": tokens_in, "tokens_out": tokens_out, "cost_usd": cost_usd,
            "priced_rows": priced_rows, "gated_on": None}


def _when(day: int) -> str:
    return f"2026-12-{day:02d}T00:00:00+00:00"


# --- clause 4: the two stages, in order --------------------------------------

def test_identical_bytes_hit_on_the_content_hash_stage(tmp_path):
    first = _record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))
    again = _record(tmp_path, run_id="r2", name="a-again.md", text=BODY_A, completed_at=_when(2))

    productions = rr.productions_from_records([first, again])
    verdict = rr.arm_a(productions[1], productions[:1])

    assert verdict.hit is True
    assert verdict.method == rr.METHOD_CONTENT_HASH
    assert verdict.ancestor_run_id == "r1"
    assert verdict.gap == 1


def test_reflowed_repeat_hits_the_normalized_stage_and_not_the_hash(tmp_path):
    """The second stage exists for exactly this: new bytes, same document."""
    first = _record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))
    reflow = _record(tmp_path, run_id="r2", name="a.md", text=BODY_A_REFLOWED,
                     completed_at=_when(2))
    candidate = rr.productions_from_records([reflow])[0]
    ancestor = rr.productions_from_records([first])[0]

    assert candidate.sha256 != ancestor.sha256
    assert candidate.norm_sha256 == ancestor.norm_sha256

    verdict = rr.arm_a(candidate, [ancestor])
    assert (verdict.hit, verdict.method) == (True, rr.METHOD_NORMALIZED_TEXT)


def test_reworded_sibling_is_a_miss_for_arm_a(tmp_path):
    """The disguised regime: same substance, reworded and re-pathed.

    A miss here is the correct result and the reason Arm B exists. An Arm A that
    claimed this pair would be the instrument that reports a rediscovery for every
    two notes about the same topic, which is the failure the paper measured at
    `INCUMBENT_COSINE_PEAK` and below.
    """
    first = _record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))
    sibling = _record(tmp_path, run_id="r2", name="b-20261121.md", text=BODY_DISGUISED,
                      completed_at=_when(2))

    verdict = rr.arm_a(rr.productions_from_records([sibling])[0],
                       rr.productions_from_records([first]))

    assert verdict.hit is False
    assert verdict.method is None and verdict.gap is None


def test_a_production_with_no_readable_artifact_is_not_a_hit(tmp_path):
    """No bytes means no evidence either way, so it cannot answer either way."""
    first = _record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))
    filed = {"run_id": "r2", "source": "youtube-digest", "completed_at": _when(2),
             "produced_ref": "backlog#4967", "produced_ref_state": rp.STATE_NAMED,
             "artifact_sha256": None, "artifact_norm_sha256": None,
             "tokens_in": 0, "tokens_out": 0, "gated_on": None}

    assert rr.productions_from_records([filed]) == []
    assert rr.arm_a(rr.productions_from_records([first])[0], []) == rr.NO_HIT


# --- clause 4: the gap, in generations ---------------------------------------

def test_gap_is_the_generation_distance_to_the_ancestor(tmp_path):
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))]
    records += [_record(tmp_path, run_id=f"r{n}", name=f"n{n}.md",
                        text=f"{BODY_DISGUISED} variant {n}", completed_at=_when(n))
                for n in range(2, 8)]
    records.append(_record(tmp_path, run_id="r8", name="a-repeat.md", text=BODY_A,
                           completed_at=_when(8)))

    productions = rr.productions_from_records(records)
    deepest = productions[-1]
    verdict = rr.arm_a(deepest, productions[:-1])

    assert deepest.generation == 8
    assert verdict.hit is True
    assert verdict.ancestor_generation == 1
    assert verdict.gap == 7, "seven generations back: rr.PAPER_MAX_ANCESTOR_GAP"


def test_measure_publishes_the_largest_gap_across_every_hit(tmp_path):
    """A near repeat and a deep repeat in one window: the published gap is the deep one.

    Generation is a production's rank in the window, not its calendar day, so the
    four unrelated productions between the ends of the deep pair are what make its
    gap 5 and not 1. The shallow pair (g7 -> g8) is there so the assertion cannot
    pass on an implementation that reported only the first or only the last hit.
    """
    schedule = [("r_a", "a.md", BODY_A, 1),
                ("r_b", "n1.md", BODY_DISGUISED + " one", 2),
                ("r_c", "n2.md", BODY_DISGUISED + " two", 3),
                ("r_d", "n3.md", BODY_DISGUISED + " three", 4),
                ("r_e", "n4.md", BODY_DISGUISED + " four", 5),
                ("r_f", "a-again.md", BODY_A, 6),
                ("r_g", "d.md", BODY_DISGUISED, 7),
                ("r_h", "d-again.md", BODY_DISGUISED, 8)]
    records = [_record(tmp_path, run_id=run_id, name=name, text=text, completed_at=_when(day))
               for run_id, name, text, day in schedule]

    measurement = rr.measure(records, source="youtube-digest", window_days=30)

    assert measurement.rediscovered == 2
    assert measurement.max_ancestor_gap == 5
    assert measurement.productions_comparable == 8
    assert measurement.share == 0.25
    assert measurement.share_ci95 is not None and measurement.share_ci95[0] < 0.25
    assert measurement.method_counts == {rr.METHOD_CONTENT_HASH: 2}
    assert "max ancestor gap 5" in measurement.deepest_hit_against_paper
    assert sorted(hit["gap"] for hit in measurement.hits) == [1, 5]


def test_generation_numbering_counts_a_production_that_named_nothing(tmp_path):
    """A run that produced nothing still occupies a generation.

    Renumbering around the gaps would shorten every distance the report prints, so
    a fleet with 21 blank artifact fields out of 180 would quietly look like a
    shallower searcher than it is.
    """
    first = _record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))
    blank = {"run_id": "r2", "source": "youtube-digest", "completed_at": _when(2),
             "produced_ref": None, "produced_ref_state": rp.STATE_UNSTATED,
             "artifact_sha256": None, "artifact_norm_sha256": None,
             "tokens_in": 0, "tokens_out": 0, "gated_on": None}
    again = _record(tmp_path, run_id="r3", name="a3.md", text=BODY_A, completed_at=_when(3))

    measurement = rr.measure([first, blank, again], source="youtube-digest")

    assert measurement.productions_comparable == 2
    assert measurement.productions_named == 2
    assert measurement.hits[0]["gap"] == 2
    assert measurement.hits[0]["ancestor_generation"] == 1


def test_share_is_over_comparable_productions_and_prices_the_hits(tmp_path):
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1),
                       tokens_in=500, tokens_out=50)]
    records.append(_record(tmp_path, run_id="r2", name="b.md", text=BODY_DISGUISED,
                           completed_at=_when(2), tokens_in=200, tokens_out=20))
    records.append(_record(tmp_path, run_id="r3", name="a3.md", text=BODY_A,
                           completed_at=_when(3), tokens_in=300, tokens_out=30))
    records.append({"run_id": "r4", "source": "youtube-digest", "completed_at": _when(4),
                    "produced_ref": rp.PRODUCED_NONE,
                    "produced_ref_state": rp.STATE_DECLARED_NONE,
                    "artifact_sha256": None, "artifact_norm_sha256": None,
                    "tokens_in": 10, "tokens_out": 1, "gated_on": None})

    measurement = rr.measure(records, source="youtube-digest", total_rows=4)

    assert measurement.productions_total == 4
    assert measurement.productions_comparable == 3
    assert measurement.rediscovered == 1
    assert measurement.share == 1 / 3
    assert measurement.rediscovered_tokens_in == 300
    assert measurement.rediscovered_tokens_out == 30


# --- the published artifact --------------------------------------------------

def test_report_names_the_incumbent_and_says_arm_b_did_not_run(tmp_path):
    """A next pass inherits a comparison, not an implied result.

    The 0.54 figure is the paper's best cosine-family operator, and Arm B is out of
    this round on purpose: a judge arm scored against labels its own author wrote is
    not an evaluation. Both facts have to be in the artifact, or silence reads as
    "the judge arm was tried and lost".
    """
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1)),
               _record(tmp_path, run_id="r2", name="a2.md", text=BODY_A, completed_at=_when(2))]
    payload = rr.report_dict(rr.measure(records, source="youtube-digest", window_days=30),
                             as_at="20261207T120000Z")

    assert payload["incumbent_cosine_peak"] == rr.INCUMBENT_COSINE_PEAK == 0.54
    assert "0.54" in payload["incumbent_comparison"]
    assert payload["arm_b"] == rr.ARM_B_STATUS
    assert "not_evaluated" in payload["arm_b"]
    assert payload["gated_on"] is None
    assert payload["window"] == "last 30 days of runs rows"
    assert payload["sources_covered"] == ["youtube-digest"]


def test_markdown_report_names_window_source_denominator_and_gap(tmp_path):
    """The prose report states the four things a share has to state to be checkable.

    Window, source kind, the denominator the share is over, and the deepest gap: a
    percentage without those four is the kind of figure the next pass quotes without
    being able to re-derive it, which is the failure this item's own corrections list
    keeps naming.
    """
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1)),
               _record(tmp_path, run_id="r2", name="b.md", text=BODY_DISGUISED,
                       completed_at=_when(2)),
               _record(tmp_path, run_id="r3", name="a3.md", text=BODY_A, completed_at=_when(3))]
    measurement = rr.measure(records, source="youtube-digest", window_days=30)
    payload = rr.report_dict(measurement, as_at="20261207T120000Z")

    prose = rr._report_markdown(payload)

    assert "`youtube-digest`" in prose
    assert "last 30 days of runs rows" in prose
    assert ("| productions Arm A could compare (readable artifact) | "
            f"{measurement.productions_comparable} |") in prose
    assert "| max ancestor gap (generations) | 2 |" in prose
    assert "tree=" in rr.report_dict(measurement, as_at="x")["tree"]


def test_report_and_markdown_land_under_the_provenance_dir_and_never_in_the_repo(tmp_path):
    target = tmp_path / "pipeline" / "run-provenance"
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))]
    payload = rr.report_dict(rr.measure(records, source="youtube-digest"),
                             as_at="20261207T120000Z")

    json_path = rr.write_report(payload, out_dir=target)
    md_path = rr.write_markdown_report(payload, out_dir=target)

    assert json_path.parent == target == md_path.parent
    assert json_path.name == "20261207T120000Z.youtube-digest.rediscovery.json"
    assert md_path.name == "20261207T120000Z.youtube-digest.rediscovery.md"
    published = json.loads(json_path.read_text(encoding="utf-8"))
    assert published["gated_on"] is None
    prose = md_path.read_text(encoding="utf-8")
    assert "## The share, with its denominator" in prose
    assert "Arm A could compare" in prose
    assert not list(REPO_ROOT.rglob("*.rediscovery.json"))
    assert not list(REPO_ROOT.rglob("*.rediscovery.md"))


def test_with_no_out_dir_every_writer_aims_at_the_provenance_dir(tmp_path, monkeypatch):
    """Call the writers the way the CLI does, with no path, and check where they land.

    Both writers take `out_dir=None` and resolve it at call time through
    `paths.RUN_PROVENANCE_DIR`, so moving that one constant moves every artifact
    this instrument emits - which is also what keeps a worktree's run inside its own
    gitignored data tree instead of the checkout.
    """
    moved = tmp_path / "pipeline" / "run-provenance"
    monkeypatch.setattr(rr.paths, "RUN_PROVENANCE_DIR", moved)
    monkeypatch.setattr(rp.paths, "RUN_PROVENANCE_DIR", moved)
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A, completed_at=_when(1))]
    payload = rr.report_dict(rr.measure(records, source="youtube-digest"),
                             as_at="20261207T120000Z")

    json_path = rr.write_report(payload)
    md_path = rr.write_markdown_report(payload)
    jsonl_path = rp.write_jsonl(records, source="youtube-digest", as_at="20261207T120000Z")

    for path in (json_path, md_path, jsonl_path):
        assert path.parent == moved, path
        assert path.is_file()
    assert jsonl_path.name == "20261207T120000Z.youtube-digest.provenance.jsonl"


# --- what a dollar figure is allowed to mean ---------------------------------

def test_an_unpriced_window_says_its_dollar_figure_is_absent(tmp_path):
    """A hit whose usage row carries no price must not publish a bare `0.0`.

    Every one of the 31,380 rows in `usage.db` has `cost_usd = 0` as at 2026-12-07
    (`select count(*), sum(cost_usd), sum(cost_usd>0) from usage` -> `31380|0.0|0`),
    so `rediscovered_cost_usd: 0.0` beside a real token count is a store that records
    no price, not a rediscovery that cost nothing. The report says which of the two it
    is publishing, in both renderings, because a reader who quotes the JSON is not
    necessarily the reader who can see the store.
    """
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A,
                       completed_at=_when(1), tokens_in=500, tokens_out=50),
               _record(tmp_path, run_id="r2", name="a2.md", text=BODY_A,
                       completed_at=_when(2), tokens_in=300, tokens_out=30)]
    measurement = rr.measure(records, source="youtube-digest")
    payload = rr.report_dict(measurement, as_at="20261207T120000Z")

    assert measurement.rediscovered == 1
    assert measurement.rediscovered_cost_usd == 0.0
    assert measurement.rediscovered_priced_rows == 0
    assert measurement.price_basis == rr.UNPRICED_STORE_NOTE
    assert "ABSENT price" in payload["price_basis"]
    assert "## What the dollar figure means" in rr._report_markdown(payload)
    assert rr.UNPRICED_STORE_NOTE in rr._report_markdown(payload)


def test_a_priced_window_publishes_the_sum_instead_of_the_absence(tmp_path):
    """The branch is taken from the rows, not from a constant about the store.

    Flip the same fixture to usage rows that carry a price and the unpriced warning
    has to disappear on its own, with no code change - otherwise the note would be a
    claim about `usage.db` that outlives the state it describes and the report would
    under-report a cost it actually measured.
    """
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A,
                       completed_at=_when(1), cost_usd=0.1, priced_rows=1),
               _record(tmp_path, run_id="r2", name="a2.md", text=BODY_A,
                       completed_at=_when(2), cost_usd=0.42, priced_rows=2)]
    measurement = rr.measure(records, source="youtube-digest")

    assert measurement.rediscovered_cost_usd == 0.42
    assert measurement.rediscovered_priced_rows == 2
    assert "2 priced usage row(s)" in measurement.price_basis
    assert measurement.price_basis != rr.UNPRICED_STORE_NOTE
    assert "ABSENT price" not in measurement.price_basis


def test_a_window_with_no_hit_has_nothing_to_price(tmp_path):
    """Zero hits publishes 'nothing to price', not a zero that reads as free."""
    records = [_record(tmp_path, run_id="r1", name="a.md", text=BODY_A,
                       completed_at=_when(1)),
               _record(tmp_path, run_id="r2", name="b.md", text=BODY_DISGUISED,
                       completed_at=_when(2))]
    measurement = rr.measure(records, source="youtube-digest")

    assert measurement.rediscovered == 0
    assert measurement.price_basis == "no rediscovered production to price"
