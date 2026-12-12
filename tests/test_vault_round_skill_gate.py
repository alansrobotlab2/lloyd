"""#711: the vault-landing skill rails — activation enforcing since #2148, the
body-line ceiling enforcing since #2158.

A tmp vault, fixture skills and a fixture corpus: the candidate is a real
SKILL.md on disk and the current text is the vault's HEAD, exactly as a
consolidation landing sees them, so this runs in the gate's `not live_vault`
rung. Both flags now ship on, so the enforcement nodes stand on the shipped
default with no monkeypatch of them, and the log-only behaviour the
off-by-default nodes used to cover is pinned in each rail with the flag stood
down explicitly (#2148 clause 5, mirrored for the ceiling by #2158). Two nodes
here read the real tree rather than the tmp one: the activation witness node
re-derives the ledger figures that flip was ruled on from the bytes the vault
committed, tolerating an absent vault root the way #2046's witness node does,
and the last one re-reads `vault_round.py` and `architecture/skills.md` to pin
that no surface still defers the ceiling flip to a person. The final section is #5015's
new arm: a landing that ADDS a skill, judged against the skills the diff did not
touch, log-only at its shipped constant.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import skill_activation as A
from scripts.automod import state as S, vault_round as V
from tests.skill_folder import disk_skill_folder, sections  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

TEA = "tea-brewing"
RECORDS = [
    {"id": "p1", "turn": "how long should I steep oolong", "expected_skills": [TEA]},
    {"id": "p2", "turn": "what temperature for green leaves", "expected_skills": [TEA]},
    {"id": "p3", "turn": "steep the oolong again please", "expected_skills": [TEA]},
    {"id": "p4", "turn": "brew a pot of tea for me", "expected_skills": [TEA]},
    {"id": "p5", "turn": "the green leaves taste bitter, what temperature", "expected_skills": [TEA]},
    {"id": "n1", "turn": "make coffee in the french press", "expected_skills": ["coffee-making"]},
    {"id": "n2", "turn": "espresso shot is too sour", "expected_skills": ["coffee-making"]},
    {"id": "n3", "turn": "grind coffee beans coarse for french press", "expected_skills": ["coffee-making"]},
    {"id": "n4", "turn": "restart the backend server now", "expected_skills": [], "expected_empty": True},
    {"id": "n5", "turn": "what's the weather tomorrow afternoon", "expected_skills": [], "expected_empty": True},
]
BASE = "steep oolong leaves"                                       # recall 0.6, 0 false
BETTER = "steep oolong and green leaves at the right temperature"  # recall 1.0, 0 false
NOISY = BASE + ", coffee espresso french press"                    # recall 0.6, 2 false
WORSE = "brewing guide"                                            # recall 0.2, 0 false
# Different bytes, the same scores as BASE (recall 0.6, 0 false triggers): the
# reword a consolidation run actually writes, which the rail must not mistake for
# a regression just because the file changed.
UNCHANGED = "steep oolong leaves for three minutes"


def _md(desc, name=TEA):
    return f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


@pytest.fixture
def vault(tmp_path, monkeypatch):
    r = tmp_path / "obsidian"
    for slug in (TEA, "uncovered"):
        (r / "skills" / slug).mkdir(parents=True)
    (r / "skills" / TEA / "SKILL.md").write_text(_md(BASE))
    (r / "skills" / "uncovered" / "SKILL.md").write_text(_md("knit wool scarves", "uncovered"))
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    git(r, "config", "user.email", "t@e.com"); git(r, "config", "user.name", "t")
    git(r, "add", "-A"); git(r, "commit", "-q", "-m", "base")
    monkeypatch.setattr(V, "VAULT", r)
    monkeypatch.setattr(S, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(V, "loader_errors", lambda paths: [])
    coffee = A.skill_from_text("coffee-making",
                               _md("coffee french press espresso grinder beans", "coffee-making"))
    monkeypatch.setattr(A, "load_spec", lambda *a, **k: {
        "skills": {TEA: {"recall_floor": 0.6}}, "extra_records": []})
    monkeypatch.setattr(A, "load_records", lambda *a, **k: RECORDS)
    monkeypatch.setattr(A, "base_skills", lambda: [coffee])
    return r


def _rewrite(vault, desc):
    (vault / "skills" / TEA / "SKILL.md").write_text(_md(desc))


def test_both_skill_rails_ship_enforcing_and_are_ruled_separately():
    """#2148 clause 5 (first half) and #2158: the two flags' shipped values, off the module.

    Both rails now enforce, and the node says so because each was ruled on its
    own evidence — the two flags do not travel together, and a later reader who
    assumed they did could stand the wrong one down. The activation rail is on
    because nine days of its own `skill_gate` rows said it would have refused
    nothing — 137 rows, 0 would-refusals, the bytes the witness node of this
    file re-derives (#2148). The body-line ceiling is on because the log #1985
    shipped caught two real over-cap landings — one 103-line body that landed
    on 2026-10-03 and had to be hand-fixed, and #1534 at 116 lines whose only
    red check was a `live_vault` node the gate deselects — and #2158 ruled the
    five-skill sample enforcing over that log on 2026-10-04.
    """
    assert V.SKILL_ACTIVATION_ENFORCE is True
    assert V.SKILL_BODY_ENFORCE is True


@pytest.mark.parametrize("desc, why", [(NOISY, "false triggers 0 -> 2"),
                                       (WORSE, "recall 0.2 under the floor 0.6")])
def test_the_shipped_default_refuses_a_degraded_skill_and_puts_it_back(vault, desc, why):
    """#2148 clauses 1 and 2, at the shipped value: no monkeypatch of the flag here.

    The flag is off the module, not off a fixture, because what is being shipped
    is the default. Everything the refusal is claimed to do is read out of the
    ledger file rather than out of the raised message's shape: the row must be the
    refusal row (`ok: False`), it must carry the same `skill_gate` rows a passing
    landing carries, and the reason in them must name the rail that fired — false
    triggers or recall under the floor — which is the half #2148 exists to fix,
    since the gate used to run only after validation had already passed.
    """
    rel = f"skills/{TEA}/SKILL.md"
    _rewrite(vault, desc)
    # Measured BEFORE the land, and that order is load-bearing: the land puts the
    # file back, so the same call afterwards reports "no regression" and any
    # comparison made then would pass against a row that named nothing.
    before = V.skill_activation_findings([rel])
    [finding] = before
    assert finding["would_refuse"] is True and why in finding["reason"]
    with pytest.raises(V.VaultRoundError, match="skill activation") as raised:
        V.land([rel], "degrade tea")
    assert rel in str(raised.value), "the refusal names the path it refused"
    assert (vault / rel).read_text() == _md(BASE), "the candidate is gone from the tree"
    assert git(vault, "show", f"HEAD:{rel}").stdout == (vault / rel).read_text(), \
        "the tracked SKILL.md is not byte-identical to HEAD"
    assert git(vault, "status", "--porcelain").stdout == "", "nothing left staged behind it"
    [row] = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "vault_land"]
    assert row["ok"] is False and row["reverted"] == [rel], row
    assert row["skill_gate"] == before, (
        "the refusal row does not carry the rows the passing row would carry")
    [gate] = row["skill_gate"]
    assert {"skill", "has_eval", "would_refuse", "reason"} <= set(gate), sorted(gate)
    assert gate["skill"] == TEA and gate["has_eval"] is True and gate["would_refuse"] is True
    assert why in gate["reason"], f"the row does not name the rail: {gate['reason']}"


def test_the_shipped_default_lands_a_reword_the_scores_do_not_move(vault):
    """#2148 clause 1, the unchanged leg: new bytes, the same recall and the same
    false-trigger count, so nothing is a regression and the landing goes through."""
    rel = f"skills/{TEA}/SKILL.md"
    _rewrite(vault, UNCHANGED)
    out = V.land([rel], "reword the tea skill")
    assert out["ok"] is True
    [gate] = out["skill_gate"]
    assert gate["would_refuse"] is False and gate["reason"] == "no regression"
    assert gate["candidate"] == gate["current"], "measured, and identical to HEAD"


def test_the_shipped_default_lands_an_improved_skill(vault):
    """#2148 clause 1, the improved leg: the whole point of the rail is to let
    this through, so it is pinned at the shipped default and not under a flag."""
    rel = f"skills/{TEA}/SKILL.md"
    _rewrite(vault, BETTER)
    out = V.land([rel], "sharpen tea")
    [gate] = out["skill_gate"]
    assert gate["would_refuse"] is False
    assert gate["candidate"]["recall"] == 1.0 and gate["current"]["recall"] == 0.6


def test_the_flag_stood_down_by_hand_lands_a_would_refuse_and_logs_it(vault, monkeypatch):
    """#2148 clause 5, second half: the log-only behaviour the old default node covered.

    The node this replaced let a degraded body through *because the module shipped
    off*, and asserted that off-ness. The module no longer ships off, so the
    behaviour stays pinned the only way that still means something: the flag stood
    down in this node, explicitly, rather than inherited from the default. What it
    must still do is land the change and record what it would have refused — that
    is the log the flip was ruled on, so it cannot go silent with the flip.
    """
    monkeypatch.setattr(V, "SKILL_ACTIVATION_ENFORCE", False)
    _rewrite(vault, NOISY)
    out = V.land([f"skills/{TEA}/SKILL.md"], "degrade tea")
    assert out["ok"] is True
    [row] = out["skill_gate"]
    assert row["skill"] == TEA and row["would_refuse"] is True
    assert "false triggers 0 -> 2" in row["reason"]
    ev = [e for e in S.read_events(path=S.LEDGER_PATH) if e.get("event") == "vault_land"][-1]
    assert ev["skill_gate"] == out["skill_gate"], "the committed row says the same thing"


def test_a_skill_with_no_eval_is_never_blockable(vault):
    """#2148 clause 3: the corpus, not a list, decides what enforcement can reach.

    No monkeypatch: enforcement is the shipped default now, and this is the bound
    that made shipping it narrow. In this fixture one slug carries a floor, so
    only it is blockable; in the real `eval/skill_activation_cases.yaml` five
    slugs carry one and the other 124 of the 137 witness rows the last node reads
    are exactly the row asserted below — `has_eval: False`, never refused.
    """
    (vault / "skills" / "uncovered" / "SKILL.md").write_text(_md("anything at all", "uncovered"))
    out = V.land(["skills/uncovered/SKILL.md"], "edit uncovered")
    [row] = out["skill_gate"]
    assert row == {"skill": "uncovered", "has_eval": False, "would_refuse": False,
                   "reason": "no activation eval for this skill"}


def test_a_gate_that_breaks_does_not_block(vault, monkeypatch):
    """#2148 clause 4: turning the rail on did not make it able to block on its own
    failure. No monkeypatch of the flag — this is the enforcing default meeting a
    scoring call that raises, which is the case a person would otherwise fear.

    Both rails read the inventory through `base_skills()`, so a dead disk takes the
    cross-inventory arm (#5015) down with the per-skill gate, and the selection below
    by `kind` is the point rather than a convenience: each rail has to abstain in a
    row of its own. One row saying "unavailable" for a landing that asked two
    questions would let a library-wide read failure pass for the cross arm's own
    clean result, which is the ambiguity #5015's zero-yield outcome depends on.
    """
    monkeypatch.setattr(A, "base_skills", lambda: (_ for _ in ()).throw(OSError("disk")))
    _rewrite(vault, NOISY)
    out = V.land([f"skills/{TEA}/SKILL.md"], "degrade tea")
    [row] = [r for r in out["skill_gate"] if r.get("kind") != "cross_inventory"]
    assert row["would_refuse"] is False and row["reason"].startswith("gate unavailable")
    [cross] = [r for r in out["skill_gate"] if r.get("kind") == "cross_inventory"]
    assert cross["would_refuse"] is False
    assert cross["reason"].startswith("cross-inventory pass unavailable"), cross


# ── #2148: the ledger bytes the flip was ruled on, as committed evidence ──────
#
# The comment above `SKILL_ACTIVATION_ENFORCE` quotes one report: over the window
# the rail logged, it would have refused nothing. That report lived in
# `~/.local/state/lloyd-automod/promotions.jsonl` — one machine's state dir, folded
# by the groundskeeper — so #2148's clause 6 asked for the rows themselves to be
# committed. They are, at the vault path below: 137 lines, one per `skill_gate`
# entry, each beside its landing's `created_at`, `commit`, `item_id` and skill
# paths. A dated filename, not the `backlog/data/` promotions mirror that clause 6
# names: that path is the wholesale copy #2050 retired and #2064 deleted, and
# `test_no_reader_under_tests_or_scripts_opens_the_retired_mirror` in
# `tests/test_automod_vault_round.py` refuses a new file naming it — the same wall
# round SM_20261002_233736 hit with the same clause shape on #2079, which resolved
# it the same way.

WITNESS_VAULT_PATH = "backlog/data/2026-10-04.2148-skill-activation-witness.jsonl"


def test_the_committed_witness_bytes_hold_the_rows_the_flip_is_ruled_on():
    """#2148 clause 6: every number the flag is set on, re-derived from committed bytes.

    The figures in `SKILL_ACTIVATION_ENFORCE`'s comment are asserted here against
    the vault's copy of the ledger extract — 137 rows, 0 of them a would-refusal,
    13 of them on a covered skill — so the flip rests on bytes in the vault's
    history rather than on a claim about one machine's state dir. That is what
    makes the report falsifiable: a reader with the file and no ledger can run the
    same counts, and a witness rewritten to flatter the rail reddens this node.
    The durable leg tolerates an absent vault root the way #2046's witness node
    does, because the gate's tree may not carry one; the figures themselves are
    pinned here, so an absent root says "this leg did not run", never "clean".
    """
    import collections
    import json

    import scripts.automod.review as RV

    roots = [r for r in RV.REVIEW_EVIDENCE_ROOTS if r.is_dir()]
    if not roots:
        pytest.skip("no vault root on this tree, so the durable witness leg cannot be read")
    witness = roots[0] / WITNESS_VAULT_PATH
    assert witness.is_file(), (
        f"the witness bytes are not on the vault's main: {witness} — the flip's "
        f"report has no evidence behind it until they are re-landed")
    lines = witness.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 137, f"{len(lines)} rows, not the 137 the item quotes"
    rows = [json.loads(line) for line in lines]
    assert all({"skill", "has_eval", "would_refuse", "reason"} <= set(r) for r in rows), \
        "a witness row that does not carry the four fields the ledger row carries"
    assert sum(1 for r in rows if r["would_refuse"]) == 0, (
        "a would-refusal in these bytes: the ruling below is no longer 0 refusals "
        "on 137 rows, and the flag's comment has to be re-measured, not re-quoted")
    assert sum(1 for r in rows if r["has_eval"]) == 13, "covered-skill rows"
    assert collections.Counter(r["skill"] for r in rows if r["has_eval"]) == \
        collections.Counter({"system-health-check": 10, "voice-mode": 2,
                             "local-llm-gotchas": 1})
    assert sum(1 for r in rows
               if r["reason"] == "no activation eval for this skill") == 124
    stamps = sorted(r["created_at"] for r in rows)
    assert (stamps[0], stamps[-1]) == ("2026-09-25T01:22:44Z", "2026-10-03T23:26:57Z"), \
        "the nine days the comment names are not the window these bytes cover"
    assert len({r["commit"] for r in rows}) == 116, "one row per gate row, 116 landings"
    assert len({r["skill"] for r in rows}) == 47, "47 distinct skills touched"


# ── #1985: the body-line ceiling on a spill-sampled skill, at the writer ─────
#
# #1985 shipped the ceiling log-only and #2158 (2026-10-04) ruled it enforcing
# on the five `SPILL_SAMPLE` skills; every node below stands on the shipped
# default except the one that pins the log-only behaviour, which — exactly as
# #2148's mirror does for the activation rail — stands the flag down itself.

from scripts import skill_lint as SL

SPILLED = SL.SPILL_SAMPLE[0]


def _sized(slug: str, body_lines: int) -> str:
    """A body of exactly `body_lines` lines, all of them under one `## Steps`
    heading — so `largest_block` names a real heading, the way a real over-cap
    skill's does, and the refusal's spill advice is checkable."""
    body = "\n".join([f"# {slug}", "## Steps"]
                     + [f"step {i}" for i in range(1, body_lines - 1)])
    return f"---\nname: {slug}\ndescription: knit wool scarves\n---\n{body}\n"


def _write_skill(vault, slug: str, body_lines: int) -> str:
    d = vault / "skills" / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(_sized(slug, body_lines))
    return f"skills/{slug}/SKILL.md"


def _ledger_rows():
    import json
    return [json.loads(l) for l in S.LEDGER_PATH.read_text().splitlines() if l.strip()]


def test_a_spilled_skill_at_the_cap_has_no_size_finding(vault):
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES)
    assert V.skill_body_findings([rel]) == []
    out = V.land([rel], "rewrite at the cap")
    assert out["ok"] and "skill_body" not in out


def test_one_line_past_the_cap_is_a_finding_naming_the_skill_and_its_count(vault):
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES + 1)
    [row] = V.skill_body_findings([rel])
    assert row["skill"] == SPILLED and row["body_lines"] == SL.MAX_BODY_LINES + 1
    assert str(SL.MAX_BODY_LINES + 1) in row["reason"]


def test_the_shipped_default_refuses_an_over_cap_rewrite_and_ledgers_the_finding(vault):
    """#2158 clause 1, at the shipped value: no monkeypatch of the flag here.

    The node this replaced pinned the opposite — `errors == []`, the over-cap
    rewrite committing, the finding merely carried on the row — because the
    module then shipped log-only. #2158 ruled the ceiling enforcing on the
    `SPILL_SAMPLE` five, so what must be true now is the refusal: `validate`
    answers with exactly the one `body-line ceiling` error, `land` raises and
    commits nothing, and the ledger row carries the `skill_body` finding beside
    its `ok: False`. That row is computed before the revert for the reason the
    activation rail's is: after `revert_paths` the sampled file is back under
    the cap or gone, and a row written afterwards would state the absence of
    the very over-cap state it is refusing.
    """
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES + 1)
    errors, _ = V.validate([rel])
    assert len(errors) == 1, f"not the one ceiling error: {errors}"
    assert "body-line ceiling" in errors[0] and rel in errors[0]
    with pytest.raises(V.VaultRoundError, match="body-line ceiling") as raised:
        V.land([rel], "push it over")
    assert rel in str(raised.value), "the refusal names the path it refused"
    assert not (vault / rel).exists(), "the untracked candidate was not left standing"
    assert git(vault, "status", "--porcelain").stdout == "", "nothing committed or staged"
    [row] = [r for r in _ledger_rows() if r.get("event") == "vault_land"]
    assert row["ok"] is False and row["reverted"] == [rel], row
    [finding] = row["skill_body"]
    assert finding["skill"] == SPILLED
    assert finding["body_lines"] == SL.MAX_BODY_LINES + 1
    assert finding["would_refuse"] is True


def test_the_refusal_names_the_ceiling_and_the_block_to_spill(vault):
    """#2158 clause 3: a refusal has to be actionable where it fires.

    The error string carries the skill path, the measured count, the 100-line
    ceiling, and the clearing action naming the largest `##`/`###` block — the
    heading `skill_lint.skill_size`'s `_largest_block` picks and its docstring
    calls "the first spill candidate" — so the writer knows which section to
    move into a sibling file without recomputing anything. The same heading
    rides on the finding row, so the ledger says it too.
    """
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES + 1)
    f = vault / rel
    content = f.read_text(encoding="utf-8")
    size = SL.skill_size(SPILLED, f, content, SL.parse_frontmatter(content)[1])
    heading = size["largest_block"]["heading"]
    assert heading == "## Steps"
    assert size["largest_block"]["lines"] == SL.MAX_BODY_LINES
    errors, _ = V.validate([rel])
    [error] = errors
    assert rel in error
    assert f"{SL.MAX_BODY_LINES + 1} lines" in error, error
    assert f"{SL.MAX_BODY_LINES}-line" in error, error
    assert heading in error, f"the refusal does not name the block to spill: {error}"
    [finding] = V.skill_body_findings([rel])
    assert finding["largest_block"]["heading"] == heading


def test_the_ceiling_measures_the_resulting_state_not_the_shrink(vault):
    """#2158 clause 4: the docstring's state-based rule, pinned both directions.

    HEAD here holds a 120-line body, committed straight through git because the
    enforcing rail now refuses any landing that would produce it. A rewrite
    that cuts 19 lines and lands at 101 SHRANK the skill and is still refused:
    the measure is the candidate's resulting state, never its delta. A rewrite
    that lands at exactly the cap is allowed however it got there. And the
    revert between the two legs restores the HEAD state — 120 lines — not the
    candidate, which is what "did not commit" has to mean for a tracked file.
    """
    rel = _write_skill(vault, SPILLED, 120)
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "a 120-line body, pre-flip bytes")
    _write_skill(vault, SPILLED, SL.MAX_BODY_LINES + 1)
    [finding] = V.skill_body_findings([rel])
    assert finding["body_lines"] == SL.MAX_BODY_LINES + 1, "measured on the candidate"
    with pytest.raises(V.VaultRoundError, match="body-line ceiling"):
        V.land([rel], "cut 19 lines, still over the cap")
    assert (vault / rel).read_text() == _sized(SPILLED, 120), "HEAD's 120 lines restored"
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES)
    assert V.validate([rel])[0] == [], "a shrink that lands at the cap must be allowed"
    assert V.land([rel], "spill until it fits")["ok"] is True


def test_the_body_rail_stood_down_by_hand_lands_an_over_cap_rewrite_and_logs_it(vault,
                                                                                monkeypatch):
    """#2158 clause 1's other half, in #2148's shape: the log-only behaviour, pinned
    with the flag stood down by hand rather than inherited from a retired default.

    The module no longer ships log-only, so "an over-cap rewrite lands and the
    row carries the finding" only still means something with
    `SKILL_BODY_ENFORCE` stood down inside the node. The behaviour itself is
    unchanged — validate is silent, the landing commits, the `skill_body`
    finding rides on the row — and that is the log #2158's ruling was made
    from, so the flip may not take it silent with it.
    """
    monkeypatch.setattr(V, "SKILL_BODY_ENFORCE", False)
    rel = _write_skill(vault, SPILLED, SL.MAX_BODY_LINES + 1)
    assert V.validate([rel])[0] == []
    out = V.land([rel], "push it over, flag stood down")
    assert out["ok"] and git(vault, "status", "--porcelain").stdout == "", "committed"
    row = [r for r in _ledger_rows() if r.get("event") == "vault_land"][-1]
    assert row["ok"] is True and "errors" not in row
    assert row["skill_body"][0]["skill"] == SPILLED
    assert row["skill_body"][0]["body_lines"] == SL.MAX_BODY_LINES + 1


def test_a_skill_outside_the_spill_sample_is_never_measured(vault):
    """#1985's scope rule, at the shipped default since #2158: no monkeypatch.

    Three times the cap and still no row: enforcement reaches
    `skill_lint.SPILL_SAMPLE` and nothing else. That scope is ruled twice over —
    #2158 set it, and #2334 ruled library-wide enforcement NO on 2026-10-08 — so
    no count of the library is quoted here. The figure this docstring carried was
    measured on 2026-10-01 and had moved by the 2026-10-07 re-run; the count that
    would decide a library-wide rule is `skill_lint.render_size`'s to print on
    every sweep, so this node keeps the scope and points at the sweep instead of
    transcribing a number that ages in a docstring.
    """
    assert "uncovered" not in SL.SPILL_SAMPLE
    rel = _write_skill(vault, "uncovered", SL.MAX_BODY_LINES * 3)
    assert V.skill_body_findings([rel]) == []
    assert V.validate([rel])[0] == []
    out = V.land([rel], "a long unsampled skill")
    assert out["ok"] and "skill_body" not in out


def test_no_surface_still_carries_the_library_wide_question_as_open():
    """#2436 clause 4: the ruling is settled, so a surface that still defers is the drift.

    This node's job inverted when #2334 ruled on 2026-10-08. It used to refuse any
    surface that took the ceiling decision out of a person's hands; the person has
    answered — SIZE stays advisory library-wide, `MAX_BODY_LINES` (100) is the
    `SPILL_SAMPLE` spill target and not a library ceiling, the p90 is rejected as a
    ceiling because it moves — so the drift is now a surface that keeps sending a
    session to a person who has already ruled. It pins the settled content in all three
    places the question was ever deferred (`skill_lint.py`'s size section and its
    constant comment are the third, graded in `tests/test_skill_lint_size.py`), and it
    pins the other half that keeps this from being won by erasure: the doc must still
    name the spill-sample scope, the constant, and the fact that widening enforcement
    needs a NEW ruled item rather than an edit.

    The section comment and constant comment in `scripts/skill_lint.py` carry the same
    ruling and are graded by `tests/test_skill_lint_size.py`, so this node reads only
    the two surfaces it is the rail for: the enforce comment in the module under test,
    and the doc that comment sends a reader to.
    """
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    doc = (ROOT / "architecture" / "skills.md").read_text(encoding="utf-8")
    here = Path(__file__).read_text(encoding="utf-8")

    # Nothing defers the flip any more, on any of the three surfaces.
    assert "human's change" not in src, "the module defers the flip again"
    assert "person" not in doc.lower(), (
        "architecture/skills.md defers the library-wide question to a person again, and "
        "#2334 settled it on 2026-10-08")
    assert "#2334" in doc and "2026-10-08" in doc, (
        "the settled ruling has to arrive dated and named, or a reader cannot tell it "
        "from the open question it replaced")

    # What the ruling IS, in the doc's words.
    dflat = " ".join(doc.split())
    for ruling in ("advisory library-wide", "`SPILL_SAMPLE` spill target", "ruled NO",
                   "MAX_BODY_LINES"):
        assert ruling in dflat, (
            f"the doc no longer states the ruling ({ruling!r}), so the surfaces that "
            f"point at it are pointing at nothing: {dflat}")

    # The scope that survives the ruling, still stated and still narrow.
    assert "cap is enforced on vault landings" in doc, (
        "the spill-sample scope is gone rather than settled: the rail would be "
        "unenforced and this doc silent about it")
    assert "fresh ruled item" in dflat, (
        "widening past SPILL_SAMPLE must read as a new ruled item's decision — without "
        "that sentence 'advisory library-wide' reads as a suggestion a round can ignore")
    assert "SPILL_SAMPLE" in src, (
        "the enforce scope is unchanged, and the comment that states it has to keep "
        "naming the set it covers")

    # And this file may not quietly restore the old rail. The needle is built at
    # runtime, because a literal here would be the deferral this assert refuses.
    deferral = "remains a " + "person"
    offending = [ln for ln in here.split(chr(10)) if deferral in ln]
    assert not offending, (
        "a surface in this file still defers the ceiling flip: " + offending[0])


#: The knowledge-write skill as the nightly skills pass maintains it, in the live
#: vault itself — the writer whose unred-checked commit reddened `main` on
#: 2026-10-04 by rewriting an index line a code test pins.
KNOWLEDGE_WRITE = "skills/nightly-reflection-knowledge-write/SKILL.md"
LIVE_VAULT = Path.home() / "obsidian"

@pytest.mark.live_vault
def test_the_knowledge_write_skill_carries_a_memory_index_pre_flight():
    """Clauses 3, 4 and 5 read off the live skill the job actually follows.

    Marked `live_vault` deliberately, which is the ruling this item exists to make:
    the skill body is owned by the nightly skills pass, and a node that reads it
    unmarked is the very failure mode #2173 is fixing — it reddens the next author's
    gate for the previous writer's edit. So this is the reporting copy, run with
    `-m live_vault`, while the *enforcement* of clause 5 is the landing rail above,
    graded on fixtures and in the gate's own selection.

    Run it with:
        .venvs/lloyd/bin/python -m pytest -m live_vault \\
            tests/test_vault_round_skill_gate.py -k pre_flight

    Why it reads the skill FOLDER, not `SKILL.md` alone. #4829 folded this step's text out
    of the body (3,148 B into `step-2-5-memory-index-preflight.md`) because the body sits
    past `SKILL_BODY_CHAR_CAP` and can only shrink. That move keeps every property this
    node grades, so the node reads the two halves separately: the ORDERING claim stays in
    `SKILL.md` — the prose that sends the run to the step must still sit above the commit
    it gates — and the step's CONTENT is graded over the span `splice_union` reassembles
    for the step's own heading, which is section-scoped exactly as the old `text[pre:commit]`
    slice was. A keyword parked under some other heading, in the body or in a sibling,
    still lands outside it.
    """
    skill = LIVE_VAULT / KNOWLEDGE_WRITE
    text = skill.read_text(encoding="utf-8")
    body = SL.parse_frontmatter(text)[1].strip("\n")
    assert len(body.splitlines()) <= SL.MAX_BODY_LINES, (
        f"the pre-flight pushed the body to {len(body.splitlines())} lines; the "
        f"vault-landing route refuses a SPILL_SAMPLE skill over "
        f"{SL.MAX_BODY_LINES}, so this commit could not land")

    pre = text.index("Memory-index pre-flight")
    commit = text.index("## Step 3: Commit")
    assert pre < commit, "the pre-flight sits after the commit step it must gate"

    union = disk_skill_folder(skill.parent, encoding="utf-8")[1]
    spans = {title: (body_start, body_end)
             for title, _line_start, body_start, body_end in sections(union)}
    moved = sorted(t for t in spans if t.startswith("Step 2.5: Memory-index pre-flight"))
    assert moved, ("the step's text is not reachable as a section of the skill folder: "
                   f"no heading of {sorted(spans)[:8]} is its own")
    start, end = spans[moved[0]]
    step = union[start:end]

    # Clause 3: it runs the validator over the whole index, and the commit is
    # forbidden on a report that is not ok — not "consider fixing".
    assert "scripts/memory/validate_memory_index.py --mode full" in step, step
    assert '"ok": false' in step and "FORBIDDEN" in step, step
    assert "2026-10-04" in step, "the step must say which commit it exists for"

    # Clause 4: a pinned index line is found before it is rewritten, and the fix
    # goes to the detail file rather than into the line.
    assert "~/lloyd/tests/" in step, step
    assert "BYTE-IDENTICAL" in step and "lloyd/memory/<slug>.md" in step, step


#: #4829 shed both nightly writers' tails to a sibling, measured with this module's own
#: ruler (`V._skill_desc_and_body`, the one `skill_contract_findings` refuses on):
#: `nightly-reflection-config` 77,528 body chars -> 21,160, and
#: `nightly-reflection-knowledge-write` 32,047 -> 30,497. Re-measure with:
#:     git -C ~/obsidian show HEAD:skills/nightly-reflection-config/SKILL.md \
#:       | .venvs/lloyd/bin/python -c "import sys; from agent_mcp.skills import \
#:         _parse_frontmatter; print(len(_parse_frontmatter(sys.stdin.read())[1]))"
#: Both bodies are STILL over `SKILL_BODY_CHAR_CAP`, so the fold bought room for the
#: nightly's appends by moving them somewhere the cap's growth arm does not police, not by
#: getting either writer under the cap — which is why the ceiling below is a re-accretion
#: rail and not a headroom figure.
CONFIG_BODY_CEILING = 30_000


#: The `nightly-reflection-config` body as the same ruler measured it the day #4829 was
#: triaged and again at the start of its round: `SKILL.md` was 77,857 characters, of which
#: `_skill_desc_and_body` scores 77,528 as body — 6.5x `SKILL_BODY_CHAR_CAP`, with the
#: 58,457-byte `## Guardrails` tail sitting at the bottom of it. The clause this number
#: serves is "the landed body is smaller than the pre-landing one", so the pre-landing one
#: has to be written down somewhere; the node below tests the landed body against HALF of
#: it, which a re-accretion of guardrail bullets onto `SKILL.md` would eventually break.
CFG_PRE_FOLD_BODY_CHARS = 77_528


def test_the_folded_writers_landed_under_the_size_gate_and_stay_there():
    """#4829 clause 3: a fold that only shrinks is not refused, and the shed holds.

    Two arms, one per half of the clause.

    * `skill_contract_findings` compares the working tree to the vault's HEAD, so on a
      committed tree it must report no `skill body size` row for either writer. That is
      the shrink arm: the growth refusal fires on `new_body > CAP and new_body > old_body`,
      so a body at 21,160 chars lands however far over 12,000 it sits — and the day this
      row appears, the thing to read is the writer's own pointer, which says appends
      belong in the sibling.
    * `CONFIG_BODY_CEILING` is the re-accretion rail. The whole point of the fold is that
      the config body stops growing at the end; if it is back over 30,000 chars, the tail
      came home and the shed is gone, whatever the sibling says.
    """
    paths = [f"skills/{slug}/SKILL.md" for slug in
             ("nightly-reflection-config", "nightly-reflection-knowledge-write")]
    cfg_body = V._skill_desc_and_body(
        (V.VAULT / paths[0]).read_text(encoding="utf-8"))[1]
    assert cfg_body * 2 < CFG_PRE_FOLD_BODY_CHARS, (
        f"the config body is {cfg_body} chars against the {CFG_PRE_FOLD_BODY_CHARS} it "
        "measured before #4829's fold — the clause is that the landed body is SMALLER "
        "than the pre-landing one, and at less than half of it the shed is real")
    rows = V.skill_contract_findings(paths)
    size_rows = [r for r in rows if r.get("gate") == "skill body size"]
    assert not size_rows, (
        "the landing gate would now refuse one of the folded writers on body size: "
        + str(size_rows))
    for rel in paths:
        text = (V.VAULT / rel).read_text(encoding="utf-8", errors="replace")
        body_chars = V._skill_desc_and_body(text)[1]
        if rel.endswith("nightly-reflection-config/SKILL.md"):
            assert body_chars <= CONFIG_BODY_CEILING, (
                f"{rel} is {body_chars} body chars against the {CONFIG_BODY_CEILING} "
                "re-accretion ceiling #4829 set after folding its 58,457-byte "
                "## Guardrails tail into guardrails.md — the nightly is writing its "
                "guardrails back into SKILL.md instead of into the sibling")
        assert body_chars > V.SKILL_BODY_CHAR_CAP, (
            f"{rel} is {body_chars} body chars, under the {V.SKILL_BODY_CHAR_CAP} the "
            "growth arm of this gate polices, which means the writer's pointer prose about "
            "being past the cap is now false and needs its reason rewritten")


def test_the_enforce_comment_names_the_doc_by_the_path_this_file_resolves():
    """#2334 clause 3: a citation two files answer to is a citation to neither.

    The comment above `SKILL_BODY_ENFORCE` recorded the ruling as standing in
    "`architecture/skills.md`", meaning the repo copy this file's own size-ruling rail
    opens as `ROOT / "architecture" / "skills.md"`. The bare name also matches the
    vault's `~/obsidian/architecture/skills.md`, and a reader who followed it there
    landed on 113 lines whose front matter still claims "34 current custom skills"
    against 197 live ones and which contain no SIZE section, no spill paragraph and
    no `MAX_BODY_LINES` at all — so the sentence that says "the doc records the
    ruling" was true of one file and false of the file the name reaches from the
    vault. #1985 and #2148 already cite that bare path with line numbers (":411",
    ":441") which exist only in the repo copy; naming the tree is the whole fix, so
    the comment has to keep naming it.
    """
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    cut = src.find("SKILL_BODY_ENFORCE = True")
    assert cut > 0, "the switch is still on, which the node above is the ruling for"
    head = src[:cut]
    comment = head[head.rfind("# #1985 shipped"):]
    assert comment.lstrip().startswith("#"), "the citation lives in the comment above it"
    flat = " ".join(comment.split())
    assert 'ROOT / "architecture" / "skills.md"' in flat, (
        "the comment must name the doc by the expression the test that checks it uses: "
        + flat)
    assert "REPO-root" in flat or "repo-root" in flat or "repo root" in flat, flat
    assert "obsidian" in flat.lower(), (
        f"it must say which other file the bare name also reaches: {flat}")
    assert "#2334" in flat and "#2158" in flat and "2026-10-08" in flat, (
        "the spill-sample ruling (#2158) and the library-wide ruling (#2334, dated) "
        "stay distinguishable in the comment that cites the doc: " + flat)

    # The path it names resolves, and is the page that actually carries both halves.
    doc = (ROOT / "architecture" / "skills.md").read_text(encoding="utf-8")
    assert "cap is enforced on vault landings" in doc, (
        "the repo copy must still carry the #2158 scope the comment cites")
    # ...and the page carries the #2334 ruling the comment now cites beside that
    # scope. A doc that quietly reverted to "this question is open" would leave the
    # comment pointing at a page that defers, which is the drift this node refuses.
    dflat = " ".join(doc.split())
    for ruling in ("advisory library-wide", "#2334", "2026-10-08",
                   "`SPILL_SAMPLE` spill target", "ruled NO", "fresh ruled item"):
        assert ruling in dflat, (
            f"the comment cites a page that no longer carries {ruling!r}: " + dflat)
    assert "person" not in doc.lower(), (
        "the doc defers the library-wide question to someone again; #2334 settled it "
        "on 2026-10-08, and this comment sends a reader there")

    # And the ambiguity the comment warns about is real rather than invented: the same
    # relative path exists in the vault and is NOT that page. If the vault arch-doc
    # cleanup (#2330's family) ever moves the SIZE ruling into the vault copy, this
    # fails and the comment gets updated — it does not silently go stale.
    twin = Path.home() / "obsidian" / "architecture" / "skills.md"
    if twin.exists():
        twin_text = twin.read_text(encoding="utf-8")
        assert "MAX_BODY_LINES" not in twin_text and "### SIZE" not in twin_text, (
            "the vault copy now carries the SIZE ruling too, so the comment's claim "
            "that only the repo copy does is stale: rewrite the comment, do not delete it")



# ── 2026-11-09 review: the authoring contract, judged on the landing's delta ──

def _write(vault, slug, desc, body="# body\n"):
    d = vault / "skills" / slug
    d.mkdir(parents=True, exist_ok=True)
    fm = "---\nname: x\n" + (f"description: {desc}\n" if desc is not None else "") + "---\n"
    (d / "SKILL.md").write_text(fm + body)
    return f"skills/{slug}/SKILL.md"


def test_contract_refuses_a_new_long_description_and_a_missing_one(vault):
    long = "Use when " + "x" * 120
    rows = V.skill_contract_findings([_write(vault, "new-long", long),
                                      _write(vault, "no-desc", None),
                                      _write(vault, "fine", "Use when fine.")])
    by = {(r["skill"], r["gate"]) for r in rows}
    assert by == {("new-long", "skill description"), ("no-desc", "skill description")}
    assert all(r["would_refuse"] for r in rows)


def test_contract_judges_growth_only(vault):
    """An already-long description or body that this landing does not lengthen lands;
    one that it lengthens is refused — the delta principle."""
    long = "Use when " + "y" * 120
    big = "# body\n" + ("line of procedure text\n" * 700)          # ~16k chars
    rel = _write(vault, "old-long", long, big)
    git(vault, "add", "-A"); git(vault, "commit", "-q", "-m", "seed")
    _write(vault, "old-long", long[:-5], big[:-500])                   # shorter both ways
    assert V.skill_contract_findings([rel]) == []
    _write(vault, "old-long", long + " more", big + "more text\n")     # longer both ways
    gates = {r["gate"] for r in V.skill_contract_findings([rel])}
    assert gates == {"skill description", "skill body size"}


def test_contract_refusal_reaches_validate_and_can_be_switched_off(vault, monkeypatch):
    rel = _write(vault, "brand-new", "Use when " + "z" * 150)
    errors, _ = V.validate([rel])
    assert any("skill description" in e and "brand-new" in e for e in errors), errors
    monkeypatch.setattr(V, "SKILL_CONTRACT_ENFORCE", False)
    assert V.skill_contract_findings([rel]) == []


# ── #4191: the refusal names the frozen population, measured at refusal time ──
#
# `skill_contract_findings` refuses a landing that creates or grows a SKILL.md body
# past `SKILL_BODY_CHAR_CAP` (12,000 chars). The refusal is right, and it was also
# silently telling each round it was alone: 30 of the 208 live skills were already
# over that ceiling on 2026-11-16, and nothing on the reason said so. The reason now
# carries the published census (#4191), counted by `skill_lint`'s own function over the
# corpus `iter_active_skills` owns — NOT parsed from
# `~/obsidian/autonomy/skill-lint-report.md`, which regenerates only on the nightly
# chain and was three days stale the day this was written.


def _corpus(tmp_path, monkeypatch, *, over: int, under: int, tag: str) -> Path:
    """Point `skill_lint`'s corpus at a temp root: `over` skills past the char cap.

    One seam is replaced — the corpus owner — because that is the only thing the
    census reads. A test that stubbed the census function itself would pin the
    plumbing and prove nothing about the count.
    """
    from agent_mcp import skills as SK
    from scripts import skill_lint as SL
    root = tmp_path / tag / "skills"
    width = 200
    for i in range(over):
        d = root / f"frozen-{tag}-{i}"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(
            "---\nname: x\ndescription: Use when frozen.\n---\n"
            + "x" * width * (SL.SKILL_BODY_CHAR_CAP // width + 40) + "\n",
            encoding="utf-8")
    for i in range(under):
        d = root / f"under-{tag}-{i}"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: x\ndescription: Use when small.\n"
                                    "---\nshort body\n", encoding="utf-8")
    monkeypatch.setattr("scripts.skill_lint.iter_active_skills",
                        lambda *a, **k: list(SK.iter_active_skills(roots=[root])))
    return root


def _body_finding(vault, slug="frozen-target"):
    """Write one skill past the cap and hand back its body-size row."""
    rel = _write(vault, slug, "Use when frozen.", "# body\n" + ("x" * 200 + "\n") * 70)
    rows = [r for r in V.skill_contract_findings([rel]) if r["gate"] == "skill body size"]
    assert rows, "a landing that grows a body past 12,000 chars must still be refused"
    return rows[0]


def test_the_body_size_refusal_names_the_frozen_population_measured_now(vault, tmp_path,
                                                                       monkeypatch):
    """#4191 clause 4: a round told to spill one skill learns how many are frozen.

    The number has to arrive from the census, in the refusal, at the moment of the
    refusal: this is what four items (#4086, #4139, #4186, #4190) each paid a spent
    unattended implement attempt to discover one skill at a time.
    """
    _corpus(tmp_path, monkeypatch, over=3, under=1, tag="a")
    row = _body_finding(vault)
    assert "3 of 4" in row["reason"], \
        "the refusal must say how many skills are already frozen, over how many: " + row["reason"]
    assert "12,000" in row["reason"], \
        "and the ceiling those skills are frozen against: " + row["reason"]
    # Same call, different corpus → different number: this is a measurement taken here,
    # not a string carried from the nightly report or from a constant.
    _corpus(tmp_path, monkeypatch, over=1, under=4, tag="b")
    assert "1 of 5" in _body_finding(vault)["reason"], \
        "the count did not move with the corpus, so it is not being measured at refusal time"


def test_the_refusal_says_siblings_already_present_are_not_the_fix(vault, tmp_path,
                                                                   monkeypatch):
    """The failure mode the census exists to name (`skills/system-health-check`): the
    spill pattern applied, the body still over. A skill with siblings on disk gets told
    that explicitly, or it will re-do the spill that is already done."""
    _corpus(tmp_path, monkeypatch, over=2, under=0, tag="c")
    rel = _write(vault, "spilled-still-over", "Use when spilled.",
                 "# body\n" + ("x" * 200 + "\n") * 70)
    (vault / "skills" / "spilled-still-over" / "reference.md").write_text("# detail\n")
    row = [r for r in V.skill_contract_findings([rel])
           if r["gate"] == "skill body size"][0]
    assert "1" in row["reason"] and "sibling" in row["reason"].lower()
    assert "not the fix" in row["reason"], \
        "a skill that already has sibling .md files has to be told the cap counts " \
        "SKILL.md's own body: " + row["reason"]


def test_a_broken_census_never_eats_the_refusal(vault, monkeypatch):
    """The census is observability bolted onto a refusal that is already justified: if
    it cannot run, the refusal ships without the note, exactly as it did before #4191."""
    def boom(*_a, **_k):
        raise RuntimeError("no corpus")
    monkeypatch.setattr("scripts.skill_lint.live_char_cap_census", boom)
    row = _body_finding(vault)
    assert row["would_refuse"] is True
    assert "12,000" in row["reason"], "the ceiling is stated even with no census: " \
        + row["reason"]
    assert "frozen against that ceiling" not in row["reason"], \
        "the note IS the census and the census is unavailable, so the reason must be " \
        "what it was before #4191 rather than a sentence with a hole in it: " \
        + row["reason"]


def test_the_census_publishes_without_refusing_anything(vault, tmp_path, monkeypatch):
    """#4191 clause 5: #2334 ruled SIZE stays advisory library-wide, so this round
    adds a measurement and NO refusal. Every skill already over the cap, untouched by
    the landing, still produces nothing — the blindness the item describes is the
    ruling's own consequence and stays exactly as it was. And the refusal row that does
    exist keeps its shape: the census went into `reason`, not into a new gate."""
    from scripts import skill_lint as SL
    assert SL.SKILL_BODY_CHAR_CAP == V.SKILL_BODY_CHAR_CAP == 12_000, \
        "the cap is not this round's to move: app/prefetch.SKILL_BODY_MAX (6000) is the " \
        "clip that makes it load-bearing, which is what #4186 ruled"
    big = "# body\n" + ("x" * 200 + "\n") * 70
    rels = [_write(vault, f"already-frozen-{i}", "Use when frozen.", big) for i in range(3)]
    git(vault, "add", "-A"); git(vault, "commit", "-q", "-m", "seed frozen skills")
    _corpus(tmp_path, monkeypatch, over=3, under=0, tag="d")
    assert V.skill_contract_findings(rels) == [], \
        "three untouched skills over the cap must produce no row: a census that started " \
        "refusing would be the library-wide enforcement #2334 ruled against"
    row = _body_finding(vault)
    assert set(row) == {"skill", "gate", "would_refuse", "body_chars", "cap", "reason"}, \
        "no new field, and above all no new gate: " + str(sorted(row))


# ── #4336: attributing a crossing must not move the ceiling or the growth arm ────────
# Appended at the file's tail rather than inserted beside the other census nodes above,
# for the reason #4332 wrote into `app/harness/protected_paths.py`: a document can cite a
# line number, and an insertion above one silently re-points the citation. The nodes above
# stay where their authors put them.


def test_attribution_arrived_without_moving_the_cap_the_flag_or_the_growth_arm(
        vault, tmp_path, monkeypatch):
    """Clause 5: #4336 reads the census, so it may not have edited what the census counts.

    Three things had to survive the attribution work, the first two pinned against the
    shipped source rather than a constant restated in a test — a restated constant is a
    second place to be wrong:

      - `SKILL_BODY_CHAR_CAP` is still 12,000 and `SKILL_CONTRACT_ENFORCE` is still True, so
        the ceiling was neither raised nor switched off to make a crossing quiet;
      - the growth arm's condition is still the shipped text — the one door that refuses a
        body CREATED over the cap or GROWN past it, and which #4336 does not own;
      - both arms still refuse under the same `gate`, with the same six row fields, and
        still carry #4191's census sentence verbatim. The attribution fields live BESIDE
        that note, on the census rows; nothing about the refusal's wording moved.

    A census that now writes a store must not start writing on a refusal's behalf either:
    the corpus here has no crossing, so `LLOYD_DATA` stays empty.
    """
    src = (Path(V.__file__).parent / "vault_round.py").read_text(encoding="utf-8")
    assert "SKILL_BODY_CHAR_CAP = 12_000" in src, \
        "the cap moved: #4336 was asked to attribute crossings, not to raise the ceiling"
    assert "SKILL_CONTRACT_ENFORCE = True" in src, \
        "the contract was disabled, which would make every crossing quiet instead of named"
    assert ("if new_body > SKILL_BODY_CHAR_CAP and (old_desc is None"
            " or new_body > old_body):") in src, \
        "the growth arm's condition changed, and this round does not own it"
    assert V.SKILL_BODY_CHAR_CAP == 12_000 and V.SKILL_CONTRACT_ENFORCE is True

    _corpus(tmp_path, monkeypatch, over=3, under=1, tag="a")
    store = tmp_path / "data"
    monkeypatch.setenv("LLOYD_DATA", str(store))
    # #4191's sentence verbatim, as `_char_cap_note` composes it for a 3-over-of-4 corpus.
    note = ". 3 of 4 live skills are already frozen against that ceiling"

    # Arm one: a body CREATED past the cap, the `old_desc is None` half.
    created = _body_finding(vault)
    assert (created["gate"], created["skill"], created["would_refuse"]) == (
        "skill body size", "frozen-target", True), created
    assert set(created) == {"skill", "gate", "would_refuse", "body_chars", "cap",
                            "reason"}, sorted(created)
    assert created["cap"] == 12_000, created
    assert "and this landing creates it" in created["reason"], created["reason"]
    assert note in created["reason"], created["reason"]

    # Arm two: a body GROWN past the cap — the half a nightly writer crosses. Same `gate`,
    # same fields, same census sentence; only the creates/grows word differs.
    rel = _write(vault, "grown", "Use when grown.", "# body\n" + ("y" * 200 + "\n") * 5)
    git(vault, "add", ".")
    git(vault, "commit", "-q", "-m", "add the skill with its body inside the cap")
    grown_rel = _write(vault, "grown", "Use when grown.", "# body\n" + ("y" * 200 + "\n") * 70)
    assert grown_rel == rel, "the grown skill must be the one this landing touches"
    rows = [r for r in V.skill_contract_findings([grown_rel])
            if r["gate"] == "skill body size"]
    assert len(rows) == 1, f"a body grown past the cap must refuse exactly once: {rows}"
    grown = rows[0]
    assert (grown["skill"], grown["would_refuse"], set(grown)) == (
        "grown", True, set(created)), grown
    assert "and this landing grows it" in grown["reason"], grown["reason"]
    assert note in grown["reason"], grown["reason"]

    assert not any(q.is_file() for q in store.rglob("*")), \
        "a census run with no crossing wrote the store from inside a refusal"


# ── #4936: the refusal has to state the rule that makes a spill OPTIONAL ───────────
#
# The arm at `vault_round.py:3091` refuses a landing that GROWS an over-cap body, so a
# skill already past 12,000 chars can still take a landing — the one that leaves the body
# exactly as long as it is. Nothing in the text a fixer reads said so: the reason named
# only the spill route, and `_char_cap_note` appended "the body has to shrink too" to that
# same reason. A round that reads only that restructures the file to reach a figure it was
# never asked to reach — which is the 29,513-char split of
# `skills/retention-sweep/SKILL.md` that #4850's owed-check ruling REJECTED on
# 2026-12-06 ("Keep skills/retention-sweep/SKILL.md frozen and byte-neutral-landable").
# The arm's BEHAVIOUR is pinned by `test_contract_judges_growth_only` (:737) above and is
# not this round's to move; what these nodes pin is that the WORDS match the behaviour.
# Appended at the tail: nodes above are cited by line number, and
# `tests/test_skill_lint_stale_prose.py:199` cites `vault_round.py:3091` by number too.


def _grown_row(vault, tmp_path, monkeypatch, slug="grown-over-cap"):
    """Seed one skill INSIDE the cap, grow it past it, hand back (row, rel).

    The `grows` half of the arm — the shape a nightly writer crosses — not the `creates`
    half that `_body_finding` uses, because clause 1 is about a landing that lengthens a
    body that already exists.
    """
    _corpus(tmp_path, monkeypatch, over=2, under=0, tag="gro")
    rel = _write(vault, slug, "Use when grown.", "# body\n" + ("y" * 200 + "\n") * 5)
    git(vault, "add", "-A")
    git(vault, "commit", "-q", "-m", "seed the skill with its body inside the cap")
    assert _write(vault, slug, "Use when grown.",
                  "# body\n" + ("y" * 200 + "\n") * 70) == rel, \
        "the grown skill must be the one this landing touches"
    rows = [r for r in V.skill_contract_findings([rel]) if r["gate"] == "skill body size"]
    assert len(rows) == 1, f"a body grown past the cap must refuse exactly once: {rows}"
    return rows[0], rel


def test_the_grown_refusal_states_the_growth_only_rule(vault, tmp_path, monkeypatch):
    """Clause 1: the reason says a non-growing landing passes, however far over it sits.

    Four claims, each pinned as text because the defect was in the text: the rule is
    GROWTH-only, the comparison is against the file's own `HEAD` body, a landing that adds
    no characters passes at any size, and coming under the cap is therefore NOT what is
    being asked. The last assert crosses the seam that matters — `validate()` composes the
    error string a refused `automod_vault_land` prints back to the round, and a rule that
    lives only in the row dict is a rule the fixer never sees.
    """
    row, rel = _grown_row(vault, tmp_path, monkeypatch)
    reason = row["reason"]
    assert "and this landing grows it" in reason, \
        "the arm's own words stay, or this is a different gate: " + reason
    assert "growth-only" in reason.lower(), \
        "the reason never names the rule that makes a spill optional: " + reason
    assert "byte-neutral" in reason.lower(), \
        "and never names the shape that actually lands: " + reason
    assert "`HEAD` body" in reason, \
        "growth-only AGAINST what has to be stated, not implied: " + reason
    assert "NOT required" in reason, \
        "so a fixer cannot read the ceiling as a figure to reach: " + reason
    # Case-folded because the shipped sentence spells the rule `GROWTH-only`; the claim
    # under test is that all three reach the composed error, not how they are capitalised.
    errors, _ = V.validate([rel])
    assert any("growth-only" in e.lower() and "byte-neutral" in e.lower()
               and "`HEAD` body" in e for e in errors), \
        "the semantics do not reach the composed error a refused landing prints: " + str(errors)


def test_no_sentence_in_the_composed_reason_asks_the_body_to_shrink(vault, tmp_path,
                                                                   monkeypatch):
    """Clause 2: the reason no longer contradicts itself on the way out.

    `_char_cap_note` used to close with "…so the body has to shrink too", composed into
    the very reason that now states coming under the cap is not required. The sibling-file
    point survives untouched in spirit — telling an already-spilled skill that another
    spill is what is owed is #4191's whole reason for existing — but shrinking stops being
    named as the requirement in either arm, grown or created.
    """
    grown, _rel = _grown_row(vault, tmp_path, monkeypatch, slug="grown-no-shrink")
    assert "shrink" not in grown["reason"].lower(), \
        "the grown arm is back to ordering a shrinking body: " + grown["reason"]

    # The created arm WITH siblings, the shape `_char_cap_note` actually appends for.
    _corpus(tmp_path, monkeypatch, over=2, under=0, tag="shr")
    rel = _write(vault, "spilled-still-over", "Use when spilled.",
                 "# body\n" + ("x" * 200 + "\n") * 70)
    (vault / "skills" / "spilled-still-over" / "reference.md").write_text("# detail\n")
    note_row = [r for r in V.skill_contract_findings([rel])
                if r["gate"] == "skill body size"][0]
    assert "1 sibling" in note_row["reason"], \
        "the sibling sentence must still be the one that fires here: " + note_row["reason"]
    assert "not the fix" in note_row["reason"], \
        "a spill already done is still not what lands this: " + note_row["reason"]
    assert "shrink" not in note_row["reason"].lower(), \
        "and the note must not name shrinking as the way through either: " + note_row["reason"]


def test_the_created_arm_still_names_the_ceiling_it_has_to_meet(vault, tmp_path,
                                                                monkeypatch):
    """The growth-only sentence must not read as a licence for a body CREATED over it.

    There is no byte-neutral landing for a file `HEAD` does not hold, so a reason that
    said "coming under the cap is not required" with no scope would send a round writing a
    new oversized skill into a refusal loop it can never exit. The created row therefore
    has to keep the spill route as the route that works there, which is what this pins
    beside the growth-only sentence both arms share.
    """
    _corpus(tmp_path, monkeypatch, over=2, under=0, tag="cre")
    row = _body_finding(vault)
    assert "growth-only" in row["reason"].lower(), row["reason"]
    assert "CREATED" in row["reason"], \
        "the one shape the ceiling does bind has to be named, or the shared sentence " \
        "is read as a licence: " + row["reason"]
    assert "move reference sections into sibling .md files" in row["reason"], \
        "and its route stays the one #4191 published: " + row["reason"]


# ── #5015: the cross-inventory row at the land door ───────────────────────────
#
# The rail above refuses a landing when the skill it REWRODE got worse. It cannot
# see the landing that ADDS a skill: a new slug has no entry in
# `eval/skill_activation_cases.yaml`, so `gate()` returns "no activation eval for
# this skill" and the batch is not blockable however `SKILL_ACTIVATION_ENFORCE` is
# set — while injection has two slots and a new competitor can push a covered skill
# out of both. These nodes run that case through the door itself, on this module's
# hermetic fixture corpus (one covered slug, `tea-brewing`, five labelled positives
# and five negatives), where two planted skills do take the two slots and the real
# matcher really does prefer them, so the row is observed rather than asserted into
# existence. `scripts/skill_activation.py`'s own section re-measures the same logic
# over the shipped corpus and the live library.
#
# The arm is log-only as #5015 ships it, so most of what these nodes have to pin is
# the negative: a cross row must not refuse a landing while its constant is False,
# must not be refused under the PER-SKILL rail's constant either (that would bind it
# by the side door), and must leave every `skill_gate` row's keys and verdict exactly
# as this file's older nodes assert them.

THIEF_A = "tea-steeping-guide"
THIEF_B = "oolong-temperature"
INERT_SLUG = "zephyr-garden-tending"
#: Topically unrelated to every turn in the fixture corpus: the control that keeps
#: the planted-thief node from passing on a rule that fires on any new skill.
INERT_DESC = "zephyr garden tending hydrangea compost trellis"


def _steal_the_two_slots(vault, monkeypatch):
    """Put the victim into the fixture inventory and land two skills that take both
    injection slots away from it. Returns the two relative paths.

    Two skills, not one: `injected()` answers with up to two names, so a single
    competitor only outranks the victim for the first slot and the victim rides on
    in second, still injected — which is a demotion from full body to excerpt, not
    the lost coverage this arm reports. A landing that adds two skills is also the
    shape a nightly consolidation batch actually has.
    """
    coffee = A.skill_from_text(
        "coffee-making", _md("coffee french press espresso grinder beans", "coffee-making"))
    tea_head = A.skill_from_text(TEA, _md(BASE))
    monkeypatch.setattr(A, "base_skills", lambda: [coffee, tea_head])
    texts = {THIEF_A: "steep oolong leaves again please pot brew",
             THIEF_B: "green leaves temperature bitter what temperature"}
    for slug, desc in texts.items():
        (vault / "skills" / slug).mkdir(parents=True)
        (vault / "skills" / slug / "SKILL.md").write_text(_md(desc, slug))
    return [f"skills/{slug}/SKILL.md" for slug in sorted(texts)]


def _cross_rows(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("kind") == "cross_inventory"]


def test_a_landing_that_takes_a_slot_emits_a_cross_inventory_row_beside_the_gate_rows(vault,
                                                                                      monkeypatch):
    """#5015 clause 4: the row, alongside the per-skill rows, naming everything a
    person needs to act on it — victim, culprit, case ids, recall before → after.

    The per-skill rows are asserted as well, and they are asserted to be the rows
    that were there before this arm existed: a created slug is not blockable, and
    the cross row has to be additive to that, not a reshaping of it.
    """
    rels = _steal_the_two_slots(vault, monkeypatch)
    rows = V.skill_activation_findings(rels)
    per_skill = [r for r in rows if r.get("kind") != "cross_inventory"]
    assert sorted(r["skill"] for r in per_skill) == sorted([THIEF_A, THIEF_B]), (
        f"the per-skill rows are the door's own and must stay one per touched slug: {rows}")
    assert set(per_skill[0]) == {"skill", "has_eval", "would_refuse", "reason"}, \
        f"the new kind changed the shape of the old rows: {sorted(per_skill[0])}"

    [cross] = _cross_rows(rows)
    assert cross["victim"] == TEA and cross["culprit"] == THIEF_A, cross
    assert cross["cases"] == ["p4"], cross
    assert cross["recall_before"] == 0.6 and cross["recall_after"] == 0.4, cross
    assert cross["recall_before"] > cross["recall_after"]
    assert cross["would_refuse"] is True
    for token in (TEA, THIEF_A, "p4", "0.6", "0.4"):
        assert token in cross["reason"], f"the reason omits {token}: {cross['reason']}"
    assert "interactive injection only" in cross["reason"], (
        "the row has to carry its own scope limit, or a clean cross verdict reads as "
        f"nothing was wrong anywhere in the library: {cross['reason']}")


def test_an_inert_new_skill_emits_no_cross_row(vault, monkeypatch):
    """#5015 clause 4's control, at the door. A skill that competes with nothing in
    the corpus lands with the per-skill rows and nothing else; an arm that fired here
    too would be logging its own noise floor, and the logged window #5015 waits on
    before binding would measure that instead of interference."""
    (vault / "skills" / INERT_SLUG).mkdir(parents=True)
    (vault / "skills" / INERT_SLUG / "SKILL.md").write_text(_md(INERT_DESC, INERT_SLUG))
    rel = f"skills/{INERT_SLUG}/SKILL.md"
    rows = V.skill_activation_findings([rel])
    assert _cross_rows(rows) == [], rows
    assert [r["skill"] for r in rows] == [INERT_SLUG]


def test_the_cross_row_is_recorded_on_the_landing_it_describes(vault, monkeypatch):
    """The row has to reach the ledger, which is where the 30-day yield is read from.

    `land()` recomputes the activation rows before `revert_paths` and writes them on
    both kinds of row (#2148); the cross rows come from the same call, so they ride
    that path rather than needing one of their own — and this node is what proves
    they do, by reading the committed ledger line instead of the returned dict.
    """
    rels = _steal_the_two_slots(vault, monkeypatch)
    out = V.land(rels, "add two tea skills that outrank tea-brewing")
    assert out["ok"] is True, out
    assert _cross_rows(out["skill_gate"]), "the passing row carries no cross row"
    [event] = [e for e in S.read_events(path=S.LEDGER_PATH)
               if e.get("event") == "vault_land"]
    assert event["skill_gate"] == out["skill_gate"], event
    assert _cross_rows(event["skill_gate"]), "the ledger row dropped the cross row"


def test_the_default_flags_land_the_thief_and_keep_the_gate_rows_untouched(vault, monkeypatch):
    """#5015 clause 5, at the shipped values: the new arm adds nothing to `errors`.

    No monkeypatch of any constant — the shipped state is the thing under test. The
    per-skill rail is still enforcing, which is the point: a cross row must not be
    able to refuse a landing through that rail's flag, because that would bind an
    arm with no logged history by the side door and read as #2148's ruling covering
    a question it was never asked.
    """
    assert V.SKILL_ACTIVATION_ENFORCE is True and V.SKILL_ACTIVATION_CROSS_ENFORCE is False
    rels = _steal_the_two_slots(vault, monkeypatch)
    errors, _buckets = V.validate(rels)
    assert not [e for e in errors if "cross-inventory" in e], errors
    out = V.land(rels, "add two tea skills that outrank tea-brewing")
    assert out["ok"] is True, out
    for row in [r for r in out["skill_gate"] if r.get("kind") != "cross_inventory"]:
        assert row == {"skill": row["skill"], "has_eval": False, "would_refuse": False,
                       "reason": "no activation eval for this skill"}, row
    assert _cross_rows(out["skill_gate"]), "log-only must still mean logged"


def test_the_cross_row_refuses_only_under_its_own_constant(vault, monkeypatch):
    """The other half of a separate flag: the branch is real, so the log-only state
    is a choice and not an unimplemented rail.

    With the constant stood up by hand the same landing is refused, the refusal names
    the CULPRIT's path rather than the victim's — #5015's own follow-on rule is that
    the fix narrows the new skill's scope clause and does not touch the victim's file
    — and the victim, the case id and the recall pair are in the message.
    """
    monkeypatch.setattr(V, "SKILL_ACTIVATION_CROSS_ENFORCE", True)
    rels = _steal_the_two_slots(vault, monkeypatch)
    with pytest.raises(V.VaultRoundError, match="cross-inventory") as raised:
        V.land(rels, "add two tea skills that outrank tea-brewing")
    msg = str(raised.value)
    assert f"skills/{THIEF_A}/SKILL.md" in msg, (
        f"the refusal must name the file to fix, not the victim's: {msg}")
    for token in (TEA, "p4", "0.6", "0.4"):
        assert token in msg, f"the refusal omits {token}: {msg}"


def test_the_cross_pass_is_asked_for_once_per_landing(vault, monkeypatch):
    """One call per landing, not one per rail.

    `validate()` splits the rows by kind because each call sweeps the labelled
    corpus twice over the inventory — once per side of the comparison — so calling
    it once per rail would double the door's cost for a row nobody is refusing on.
    """
    rels = _steal_the_two_slots(vault, monkeypatch)
    calls = []
    real = V.skill_activation_findings

    def counting(paths):
        calls.append(list(paths))
        return real(paths)

    monkeypatch.setattr(V, "skill_activation_findings", counting)
    V.validate(rels)
    assert len(calls) == 1, (
        f"the activation rail ran {len(calls)} times in one validate(): the two kinds "
        "of row are meant to come from one read")


def test_a_landing_with_no_skill_file_runs_no_cross_pass(vault):
    """No skill in the batch, no question to ask: an empty list, not an abstention
    row. An abstention row here would put "the pass could not run" on landings that
    never touched a skill, which is the same ledger ambiguity the arm exists to
    avoid."""
    (vault / "knowledge").mkdir(parents=True, exist_ok=True)
    (vault / "knowledge" / "note.md").write_text("---\ntype: note\n---\n# note\n")
    assert V.skill_activation_findings(["knowledge/note.md"]) == []


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                 "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


def test_the_activation_comment_names_the_live_slug_count():
    """#5015's last acceptance clause: the enforcement comment says how far
    enforcement reaches, and that number had drifted.

    `vault_round.py` said "the five slugs carrying a `recall_floor`" after #2812
    added youtube-digest, paper-digest and nightly-skills-management on 2026-10-16,
    which is the sentence a person reads before deciding what enforcement can and
    cannot refuse. So the number is not allowed to be prose: this node counts the
    floors in the YAML and refuses any spelled-out count in the comment that is not
    that number.
    """
    cases = yaml.safe_load(A.CASES.read_text(encoding="utf-8")) or {}
    live = sum(1 for entry in (cases.get("skills") or {}).values()
               if (entry or {}).get("recall_floor") is not None)
    assert live == len(A.load_spec()["skills"]) == 8, (
        f"{live} slugs carry a floor against {len(A.load_spec()['skills'])} covered; "
        "the two readings of the corpus disagree, so the comment cannot be checked")
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    stated = {n for word, n in _NUMBER_WORDS.items()
              if f"the {word} slugs" in src}
    assert stated == {live}, (
        f"the enforcement comment states {sorted(stated) or 'nothing'} where the corpus "
        f"has {live} slugs with a `recall_floor` — 'five' was the pre-#2812 count and "
        "is the exact drift this node refuses")


def test_the_cross_arm_ships_log_only_and_its_ruling_is_its_own():
    """The flip is not this round's to make, so the file has to say who may.

    Three things in `SKILL_ACTIVATION_CROSS_ENFORCE`'s comment, each pinned here
    because each is a claim a later reader would otherwise re-derive or, worse,
    inherit silently: the arm is log-only; the bar for binding it is a logged window
    read WITH its denominator, and an empty window is reported as no verdict rather
    than as a clean 0%; and a permanently-zero would-block rate is an acceptable
    outcome. #2148 set that precedent by reading 137 rows before flipping, and
    `test_both_skill_rails_ship_enforcing_and_are_ruled_separately` above is the
    record of what a flip looks like once the evidence exists.
    """
    assert V.SKILL_ACTIVATION_CROSS_ENFORCE is False
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    start = src.index("# #5015: the cross-inventory arm")
    comment = src[start:src.index("SKILL_ACTIVATION_CROSS_ENFORCE =")]
    assert "LOG-ONLY" in comment, "the comment must state the shipped state"
    for claim in ("denominator", "no verdict (n=0)", "permanently-zero"):
        assert claim in comment, f"the comment no longer carries {claim!r}: {comment}"
    assert "#2148" in comment, (
        "the bar this arm is bound on is #2148's precedent, and a comment without it "
        "invites a flip on a hunch")


#: What the door's cited lines hold. A number, not a count: this file's line
#: numbers are an interface, and the only way to know an edit kept them is to read
#: the construct the pointer is supposed to name. At `4dd96dd5` these were 1934 /
#: 2508 / 3019; #5013's `guards` projection widening (four hunks inside `_guards_row`,
#: +94 and -16 lines, so a net +72 entering below line 1489) moved
#: them to :2006 / :2580 / :3091, and each number below was re-read from the text
#: at the line, never computed. The same three numbers in `scripts/skill_lint.py`
#: and `app/harness/protected_paths.py` mover comments moved with them, and the
#: move is recorded in `tests/test_skill_lint_size.py::VAULT_ROUND_CITES_MOVED`.
#: A diff that shifts one of these lines changes it HERE and in both mover comments,
#: or the node below fails naming the line it found.
_CITED_INTO_VAULT_ROUND = {2006: "raise VaultRoundError",
                           2580: 'commit = _git("commit"',
                           3091: "new_body > SKILL_BODY_CHAR_CAP"}


def test_the_arm_sits_below_every_cited_line_and_above_the_cli_dispatch():
    """The arm's placement has two edges, and this round paid for both in full.

    Below the last cited line: `skill_lint.py` and `protected_paths.py` point at lines 2006,
    2580 and 3091 of `vault_round.py` by NUMBER — 1934, 2508 and 3019 before #5013's net +72,
    and the live set is `_CITED_INTO_VAULT_ROUND` below, because a pointer is kept by the
    construct it names and never by arithmetic on the old number. An insertion above any
    of them leaves a pointer naming a different construct — that is the five-node
    `tests` rung failure that refused the FIRST #5015 round, and the three asserts
    here are what it would have given for a guard like this one.

    Above the CLI dispatch: `validate()` is reached from
    `python -m scripts.automod.vault_round validate`, the dispatch runs while the
    module is still executing, and a helper defined under it does not exist yet —
    `test_the_validate_subprocess_refuses_the_cite_as_a_real_process` was red on the
    foot placement with `NameError: name '_skill_activation_errors' is not
    defined`, which is the second gate this round lost. Both edges are pinned here
    because either one, broken alone, looks like the other.

    What this docstring used to add — that the #4962 census block at the foot "can sit
    there only because nothing the dispatch calls reaches it" — was false, and #5123 is the
    bill. Five helpers sat under that dispatch and both documented subcommands reached them:
    `land` committed a vault and then died booking its `vault_land` row, and `validate` died
    with `NameError: name '_first_arm_errors' is not defined`. The dispatch is now the file's
    last top-level statement, so an appended block can no longer strand a helper under it —
    `test_the_cli_dispatch_is_the_last_top_level_statement_of_the_door` pins that on the AST,
    which is the only reading of "last" that survives the file growing.
    """
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    lines = src.splitlines()
    for n, construct in _CITED_INTO_VAULT_ROUND.items():
        assert construct in lines[n - 1], (
            f"vault_round.py:{n} now reads {lines[n - 1].strip()!r}, not {construct!r}: a "
            "number someone cited is now pointing somewhere else")
    offset_to_last_cited = sum(len(line) + 1 for line in lines[:3091])
    arm = src.index("SKILL_ACTIVATION_CROSS_ENFORCE = False")
    helpers = min(src.index("def _cross_inventory_rows"),
                  src.index("def _skill_activation_errors"))
    dispatch = src.index('if __name__ == "__main__":')
    assert arm > offset_to_last_cited, (
        "the arm moved above line 3091, the last line any note cites by number")
    assert helpers < dispatch, (
        "the arm's helpers are below the `__main__` dispatch, so the CLI route that "
        "imports this module runs validate() before they are bound — a NameError at "
        "validate, which is the door refusing by crashing rather than by ruling")


def test_the_cli_dispatch_is_the_last_top_level_statement_of_the_door():
    """#5123 clause 4. Nothing can be stranded under the dispatch, because nothing is.

    `python -m scripts.automod.vault_round` executes the module body top to bottom and runs
    the dispatch inside that same pass, so a `def` written after `if __name__ == "__main__":`
    is not bound when `main()` reaches it. Five of this door's own helpers were written after
    it — `_first_arm_errors`, and the four row splats `_land` expands unconditionally on its
    success path (`_census_row`, `_strand_unread_row`, `_table_membership_row`,
    `_sibling_unread_row`) — so both documented subcommands crashed in a child process while
    every in-process caller stayed green, since an import finishes the body before anything
    is called. #5123 moved the two-line guard to end-of-file and changed nothing else.

    Measured on the AST, not on a line count: "last" is the claim, and a byte offset of a
    number is exactly the reading that goes stale when someone appends a helper — which is
    the failure this node exists to catch, so it cannot be allowed to depend on where the
    file happens to end today.
    """
    import ast
    src = (ROOT / "scripts" / "automod" / "vault_round.py").read_text(encoding="utf-8")
    body = ast.parse(src).body
    last = body[-1]
    assert isinstance(last, ast.If), (
        f"the last top-level statement is a {type(last).__name__} at line "
        f"{last.lineno}, not the CLI dispatch: anything appended after the dispatch is "
        "defined after `main()` runs, which is the #5123 NameError")
    assert ast.unparse(last.test).replace("'", '"') == '__name__ == "__main__"', (
        f"the last `if` tests {ast.unparse(last.test)}, not `__name__ == \"__main__\"`")
    assert [ast.unparse(stmt) for stmt in last.body] == ["sys.exit(main())"], (
        f"the dispatch body is {[ast.unparse(s) for s in last.body]}, not `sys.exit(main())`")

    guards = [n for n in body if isinstance(n, ast.If) and "__name__" in ast.unparse(n.test)]
    assert len(guards) == 1, (
        f"{len(guards)} `__name__` dispatches in the door: a second one runs before the "
        "helpers below the first are bound, which is #5123 again")

    defs = [n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                              ast.ClassDef))]
    assert defs, "no module-level def parsed: the AST read is wrong, not the file"
    stranded = [f"{n.name}:{n.lineno}" for n in defs if n.lineno > last.lineno]
    assert not stranded, (
        f"defs below the CLI dispatch, unbound when it runs: {stranded} — `validate` and "
        "`land` reach below-guard code, which is how #5123's land committed a vault and then "
        "died booking its row")
    names = {n.name for n in defs}
    assert {"main", "validate", "land", "_first_arm_errors", "_census_row"} <= names, (
        f"the door no longer defines the five names this node is about: {sorted(names)[:8]}")
