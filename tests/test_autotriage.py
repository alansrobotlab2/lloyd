"""Backlog triage: a stale item is a hypothesis that failed, and that is a win.

The property this file exists to protect is that triage cannot start work from
an unverified premise. A backlog going back to February contains items whose
premise no longer holds, and acting on those produces the worst available
outcome: a confident, tested, gated change that solves a problem nobody has.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from scripts.automod import backlog as B
from workers.sources import autotriage as M


def write_item(tmp_path, item_id, *, status="draft", days_old=100, body="Do the thing.",
               name="A thing", priority="medium", board="lloyd"):
    created = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat()
    fm = {"status": status, "priority": priority, "created": created,
          "board": board, "tags": ["backlog"]}
    path = tmp_path / f"{item_id}-{name.lower().replace(' ', '-')}.md"
    path.write_text(
        f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n# {name}\n\n{body}\n",
        encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def backlog_dir(tmp_path, monkeypatch):
    d = tmp_path / "backlog"
    d.mkdir()
    monkeypatch.setattr(B, "BACKLOG_DIR", d)
    return d


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def test_only_open_items_are_candidates(backlog_dir, tmp_path):
    write_item(backlog_dir, 1, status="done")
    write_item(backlog_dir, 2, status="draft")
    write_item(backlog_dir, 3, status="closed")
    assert [i.id for i in B.open_items()] == [2]


def test_oldest_untriaged_is_selected_first(backlog_dir, tmp_path):
    """Age is the best proxy for staleness, and finding out which old items are
    still real is the whole point of the pass."""
    write_item(backlog_dir, 10, days_old=30)
    write_item(backlog_dir, 11, days_old=200)
    write_item(backlog_dir, 12, days_old=90)
    assert B.select_candidate(tmp_path / "none.jsonl").id == 11


def test_priority_overrides_age(backlog_dir, tmp_path):
    # Inverted on 2026-09-16. Oldest-first was the rule while the board was a
    # stale pile nobody had read; after the sweep read all of it, Alan's rule
    # is that the human's `priority` tag is honoured in every pool. Age still
    # breaks ties within one priority (`tests/test_backlog_priority.py`).
    write_item(backlog_dir, 20, days_old=10, priority="high")
    write_item(backlog_dir, 21, days_old=300, priority="low")
    assert B.select_candidate(tmp_path / "none.jsonl").id == 20


def test_an_already_triaged_item_is_not_reselected(backlog_dir, tmp_path):
    write_item(backlog_dir, 30, days_old=300)
    write_item(backlog_dir, 31, days_old=200)
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(json.dumps(
        {"event": "backlog_triage", "item_id": 30, "verdict": "stale"}) + "\n")
    assert B.select_candidate(ledger).id == 31


def test_nothing_left_to_triage_returns_none(backlog_dir, tmp_path):
    write_item(backlog_dir, 40)
    ledger = tmp_path / "l.jsonl"
    ledger.write_text(json.dumps(
        {"event": "backlog_triage", "item_id": 40, "verdict": "confirmed"}) + "\n")
    assert B.select_candidate(ledger) is None


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------

def test_a_retiring_verdict_closes_the_item(backlog_dir, tmp_path):
    path = write_item(backlog_dir, 50)
    item = B.load_item(path)
    B.record_verdict(item, "stale", "The module was deleted in abc1234.",
                     check="grep -n foo app/x.py", close=True)
    fm = yaml.safe_load(path.read_text().split("---\n")[1])
    assert fm["status"] == "done"
    assert fm["autotriage_retired"] == "stale"


def test_a_confirmed_verdict_leaves_the_item_open(backlog_dir, tmp_path):
    """Confirmed means there is real work — not that the work is finished."""
    path = write_item(backlog_dir, 51)
    item = B.load_item(path)
    B.record_verdict(item, "confirmed", "Still reproduces on HEAD.", close=True)
    fm = yaml.safe_load(path.read_text().split("---\n")[1])
    assert fm["status"] == "up_next"
    assert "autotriage_retired" not in fm


def test_the_evidence_is_always_written_not_just_the_conclusion(backlog_dir):
    """An item closed with no stated reason is indistinguishable from one closed
    by mistake, and auditability is the whole value of the pass."""
    path = write_item(backlog_dir, 52)
    item = B.load_item(path)
    B.record_verdict(item, "stale", "No caller remains; removed in abc1234.",
                     check="rg -n 'old_fn' app/", close=True)
    text = path.read_text()
    assert "No caller remains" in text
    assert "rg -n 'old_fn' app/" in text
    assert "Automod triage" in text
    fm = yaml.safe_load(text.split("---\n")[1])
    assert any("stale" in e for e in fm["activity_log"])


def test_an_unknown_verdict_is_refused(backlog_dir):
    path = write_item(backlog_dir, 53)
    item = B.load_item(path)
    with pytest.raises(ValueError):
        B.record_verdict(item, "probably_fine", "vibes")


def test_the_original_body_survives_annotation(backlog_dir):
    path = write_item(backlog_dir, 54, body="Original description worth keeping.")
    item = B.load_item(path)
    B.record_verdict(item, "confirmed", "Reproduced.")
    assert "Original description worth keeping." in path.read_text()


# ---------------------------------------------------------------------------
# Verdict-block parsing
# ---------------------------------------------------------------------------

def test_a_well_formed_block_parses():
    parsed = M.parse_verdict(
        "prose...\nVERDICT: already_done\nCHECK: pytest tests/test_x.py\n"
        "EVIDENCE: Fixed in 90aa609; the test now passes.\nACCEPTANCE: -")
    assert parsed["verdict"] == "already_done"
    assert parsed["check"] == "pytest tests/test_x.py"


def test_the_last_block_wins_if_the_model_restates_itself():
    parsed = M.parse_verdict(
        "VERDICT: confirmed\nCHECK: a\nEVIDENCE: first\nACCEPTANCE: x\n"
        "on reflection...\nVERDICT: stale\nCHECK: b\nEVIDENCE: second\nACCEPTANCE: -")
    assert parsed["verdict"] == "stale" and parsed["evidence"] == "second"


def test_an_invented_verdict_is_rejected():
    assert M.parse_verdict(
        "VERDICT: looks_fine\nCHECK: x\nEVIDENCE: y\nACCEPTANCE: -") is None


def test_no_block_at_all_is_none():
    assert M.parse_verdict("I had a good look and it seems fine really.") is None


@pytest.mark.parametrize("verdict", B.VERDICTS)
def test_every_declared_verdict_parses(verdict):
    parsed = M.parse_verdict(f"VERDICT: {verdict}\nCHECK: c\nEVIDENCE: e\nACCEPTANCE: -")
    assert parsed and parsed["verdict"] == verdict


# ---------------------------------------------------------------------------
# The property that matters most
# ---------------------------------------------------------------------------

def test_triage_never_starts_a_round():
    """Implementation must be a separate, explicit act.

    If triage could open a round, a wrong `confirmed` would send the gate after
    a problem that does not exist — the exact failure this pipeline is designed
    to prevent.
    """
    import inspect
    src = inspect.getsource(M)
    for forbidden in ("automod_start", "round.start", "R.start(", "promote("):
        assert forbidden not in src, f"triage must not call {forbidden}"


def test_the_prompt_states_that_retiring_is_a_good_outcome():
    """A pipeline that only counts code as progress turns a stale backlog into
    a pile of unnecessary changes."""
    assert "good outcome" in M.PROMPT
    assert "Never guess" in M.PROMPT
    assert "read-only" in M.PROMPT


def test_the_prompt_demands_evidence_and_an_acceptance_check():
    assert "Quote your evidence" in M.PROMPT
    assert "ACCEPTANCE:" in M.PROMPT


# ---------------------------------------------------------------------------
# #1738: the prompt must bound the scan, because nothing else does
#
# Before-count, from the 2026-09-28 signal report's shape-gated scan (408 session
# files, mtime >= 2026-09-27T05:00:00Z): 27 payload-gated `timed out after`
# results, 26 naming 120000 ms, 15 of them autotriage — the job on top. Triage's
# wider re-count (every unbounded Bash call, 655 files in the same window) got 58,
# 26 of them autotriage, and 19 payload-gated with 9 autotriage in the 4.5 hours
# after filing. "Payload-gated" means the call carried neither `timeout` nor
# `run_in_background`, so it died on `agent_mcp/builtin_bash.py:53`
# DEFAULT_TIMEOUT_MS = 120_000.
#
# The prompt is the only surface that reaches this job. `build_skill_prompt`
# (`workers/sources/_common.py:62`) is called only by `deep_research.py:425` and
# `youtube_digest.py:336`, so a SKILL.md edit under `skills/backlog-premise-triage/`
# is a placebo; and `app/prompt_builder.py:471-479` already injects a generic
# "pass run_in_background=true for any long-running command" into every session
# including these, which plainly is not enough — it never names the ceiling the
# command is crossing, so nothing tells the model that a repo-wide grep is on the
# far side of it.
# ---------------------------------------------------------------------------

CEILING_HEAD = "- **Bound a scan that can outlive the Bash call's 120 s ceiling.**"


def _ceiling_rule(text: str) -> str:
    """The Bash-ceiling bullet of `text`, running to the next bullet.

    Reading the bullet rather than the whole prompt is what makes the assertions
    about a *bound* mean something: a `600000` elsewhere in a 13,682-character
    prompt would be coincidence, and a bound stated in the guidance is not.
    """
    assert CEILING_HEAD in text, (
        "the prompt carries no Bash-ceiling budget line at all")
    start = text.index(CEILING_HEAD)
    tail = text[start + len(CEILING_HEAD):]
    end = tail.find("\n- ")
    return text[start:start + len(CEILING_HEAD) + (len(tail) if end == -1 else end)]


def test_the_prompt_names_the_bash_ceiling_by_number_and_its_remedy():
    """Clause 1: the number is the missing half, not the existence of backgrounding.

    `app/prompt_builder.py:471-479` has told every session about
    `run_in_background=true` all along and 27 calls still died in-window, so a
    line that only repeated it would have been the same placebo in a different
    file. The remedy has to be consumed too, which is what `output_file` is for —
    a backgrounded scan nobody reads back is a scan that did not happen.
    """
    rule = _ceiling_rule(M.PROMPT)
    assert "120 s" in rule, "the ceiling has to be named in the unit the model plans in"
    assert "120000 ms" in rule, "and in the unit the error message and the arg use"
    assert "run_in_background=true" in rule
    assert "output_file" in rule, "the remedy has to say where the answer turns up"
    assert "Read" in rule, "and that reading it back is part of it"


def test_the_ceiling_rule_survives_rendering_even_over_a_truncated_body(backlog_dir, ledger):
    """Clause 2: the guidance reaches the model, not just the module constant.

    The body is truncated to `body_chars` (default 30,000) by `render_prompt`, so a
    rule that lived inside the candidate's text would be cut here; rendering an
    item whose body runs to 40,000 characters with `body_chars=200` is what proves
    the line is part of the template every triage turn gets. The two strings are
    compared byte for byte, so a formatting difference — a stray line continuation
    lost through `.format`, say — cannot slip through as a passing substring test.
    """
    write_item(backlog_dir, 1738, body="Do it.\n\n" + ("x" * 40_000), name="Long item")
    text = M.render_prompt(B.item_by_id(1738), ledger=ledger, body_chars=200)
    assert _ceiling_rule(text) == _ceiling_rule(M.PROMPT)


def test_the_prompt_bounds_the_scan_and_never_answers_a_ceiling_with_a_bigger_one():
    """Clause 3: option (b) — a smarter platform default — is out of scope, and a
    prompt that told the model to raise `timeout` would have shipped it anyway.

    Asserted as the set of millisecond figures the rule contains: exactly the
    120000 default it is warning about. Any 6-digit ms bound added as guidance
    ("or pass `timeout: 600000`", the tool's own cap) makes that set disagree, and
    the second half keeps the figure out of the rest of the prompt too.
    """
    rule = _ceiling_rule(M.PROMPT)
    assert set(re.findall(r"\b\d{6,}\b", rule)) == {"120000"}, rule
    assert "600000" not in M.PROMPT
    assert "run_in_background=true" in rule, (
        "with the ceiling the only bound, the background route must be the remedy")


def test_the_ceiling_rule_names_the_two_command_shapes_that_actually_time_out():
    """Clause 4: recognition is the whole point of putting this in the prompt.

    Sampled from the 9 in-window autotriage timeouts: `grep -rn "timed out after"
    --include=*.py .` issued at `~/lloyd`, where the walk sweeps the vendored
    trees, and a `grep -l ... *.json` over the 2,590-file
    `~/lloyd-data/sessions`. A rule naming only a number and a flag is advice the
    model cannot match to the command it is about to press Return on — and the
    bullet two above this one already scopes those same greps for *correctness*
    (`git grep` instead of `grep -r`), which is why this one has to say the shapes
    are still too big to wait for even when scoped.
    """
    rule = _ceiling_rule(M.PROMPT)
    assert "grep -r" in rule, "the recursive grep shape"
    assert "`~/lloyd`" in rule, "under Lloyd's own tree"
    assert "~/lloyd-data/sessions" in rule and "*.json" in rule, "and the sessions scan"
    assert "vendored" in rule, "the vendored walk is why scoping does not fix the time"


# ---------------------------------------------------------------------------
# #1800: the sweep path gets the same ceiling bullet, out of the same constant
#
# The bullet above shipped in `PROMPT` only (1750f88d, #1738), and the owed-check
# measurement that asked for the sweep copy counted the gap: 52/52 post-landing
# single-item sessions carried the bullet, 0/110 sweep sessions did, and 0 of those
# 110 ever passed `run_in_background=true`. Sweep-attributable payload-gated
# timeouts went 2/44 -> 2/29 sessions across that landing (0.045 -> 0.069 per
# session, i.e. UP) while single-item fell 24/137 -> 2/52 (0.175 -> 0.038), which
# is why the sweep is the source to fix next and not the group path: group ran 1
# session in the same 2026-09-24 -> 2026-09-29 window, with 0 timeouts.
# ---------------------------------------------------------------------------


def test_the_sweep_prompt_carries_the_same_ceiling_and_the_same_remedy():
    """Clause 1: a sweep greps for evidence too and dies on the same default.

    Asserted through `_ceiling_rule`, the extractor the single-item tests use, so
    the sweep copy is held to the same content as the single-item one: the ceiling
    in both units, and backgrounding-plus-reading-back as the only remedy.
    """
    rule = _ceiling_rule(M.SWEEP_PROMPT)
    assert "120 s" in rule, "the unit the model plans in"
    assert "120000 ms" in rule, "and the unit the error message and the arg use"
    assert "run_in_background=true" in rule
    assert "output_file" in rule and "Read" in rule, (
        "the remedy is to background the scan and read back what it wrote")


def test_the_sweep_prompt_names_the_shapes_that_cross_the_ceiling_in_a_sweep():
    """Clause 2: a sweep's own commands, not the single-item pass's.

    The two shapes measured in the sweep's own timeouts: a chained evidence
    command (`Read` the item or vault note, then grep under `~/lloyd` in the same
    call), and an over-many-files scan of a corpus thousands of files deep.
    Asserted against the whole prompt because they sit in the sweep's own sentence,
    which follows the shared bullet — and the last assertion keeps that sentence out
    of the shared text, so it cannot arrive in `PROMPT` by the back door.
    """
    for probe in ("chained evidence command", "over-many-files scan", "grep -rn",
                  "vault note", "~/lloyd", "~/obsidian/backlog",
                  "~/lloyd-data/sessions"):
        assert probe in M.SWEEP_PROMPT, f"sweep prompt names no {probe!r} shape"
    assert "over-many-files" not in _ceiling_rule(M.SWEEP_PROMPT), (
        "the shapes are the sweep's own sentence, not part of the shared bullet")


def test_the_ceiling_bullet_is_one_constant_both_prompts_share_verbatim():
    """Clause 3: the two copies could not be edited apart even by accident.

    `src.count(CEILING_HEAD) == 1` is the source-level half of the acceptance check
    (`git grep -n "Bound a scan"` showing one hit); the equalities are the rendered
    half — each prompt carries the constant byte for byte, so editing one copy is
    editing both, which is the drift a second hand-copied bullet would reopen.
    """
    import inspect
    src = inspect.getsource(M)
    assert src.count(CEILING_HEAD) == 1, (
        "the ceiling text exists more than once in the source: someone hand-copied "
        "it instead of reusing BASH_CEILING_BULLET")
    assert M.BASH_CEILING_BULLET in M.PROMPT
    assert M.BASH_CEILING_BULLET in M.SWEEP_PROMPT
    assert _ceiling_rule(M.PROMPT) == M.BASH_CEILING_BULLET
    assert _ceiling_rule(M.SWEEP_PROMPT) == M.BASH_CEILING_BULLET


def test_the_sweep_prompt_still_ends_with_its_verdict_block_after_the_bullet():
    """Clause 4: guidance landing after "nothing after it" is guidance ignored.

    `_SWEEP_LINE`/`_SWEEP_WORTH`/`_SWEEP_SIZE` parse the `SWEEP_VERDICTS:` block,
    and the template is what the sweep is told to finish on, so the bullet has to
    precede both — inserted between the steps and the `Rules:` paragraph.
    """
    bullet_at = M.SWEEP_PROMPT.index(M.BASH_CEILING_BULLET)
    assert bullet_at < M.SWEEP_PROMPT.index("SWEEP_VERDICTS:")
    assert bullet_at < M.SWEEP_PROMPT.index(
        "Finish with exactly this block and nothing after it:")
    assert M.SWEEP_PROMPT.rstrip().endswith("(one line per item; every item listed)")


def test_a_two_item_sweep_render_carries_the_bullet_and_no_bigger_bound(backlog_dir):
    """Clause 5, first half: the guidance reaches the sweep turn, not just the module.

    Rendered the way `_execute_sweep` renders it — `SWEEP_PROMPT.format` over
    `_render_cluster` (`workers/sources/autotriage.py:2034-2035`) — for a two-item batch.
    The millisecond set is #1738's guard carried over: exactly the 120000 default the
    bullet warns about, so no bigger bound entered the sweep text either, and the
    regex keeps an instruction like `timeout: 600000` out of it in prose form too.
    """
    write_item(backlog_dir, 1800, name="Sweep ceiling", body="Bound the scan.")
    write_item(backlog_dir, 1801, name="Another item", body="An unrelated claim.")
    members = [B.item_by_id(1800), B.item_by_id(1801)]
    assert [m.id for m in members] == [1800, 1801], "the two fixtures did not land"
    rendered = M.SWEEP_PROMPT.format(
        n=2, batch_id=B.sweep_batch_id([m.id for m in members]),
        items=M._render_cluster(members, 1500))
    assert M.BASH_CEILING_BULLET in rendered, "the bullet did not survive .format"
    assert set(re.findall(r"\b\d{6,}\b", rendered)) == {"120000"}, rendered
    assert not re.search(r"timeout\s*[:=]\s*[\"']?\d", rendered), (
        "the prompt must not answer a ceiling by asking for a bigger one")
    assert "600000" not in rendered
    assert rendered.rstrip().endswith("(one line per item; every item listed)"), (
        "the rendered prompt no longer closes on the verdict template")


def test_the_group_prompt_stays_without_the_bullet_and_the_ruling_is_in_code():
    """Clause 5, second half: near-zero traffic, so the omission is a decision.

    The group path ran 1 session in the 2026-09-24 -> 2026-09-29 window with 0
    payload-gated timeouts, so there is nothing for that prompt to prevent. The
    ruling is asserted as text in the module, above the literal, because an
    unexplained absence reads as an oversight and gets "fixed" by whichever session
    notices next — spending prompt tokens on a path with no observed failure.
    """
    import inspect
    src = inspect.getsource(M)
    assert CEILING_HEAD not in M.GROUP_PROMPT
    assert M.BASH_CEILING_BULLET not in M.GROUP_PROMPT
    assert "run_in_background" not in M.GROUP_PROMPT and "120000" not in M.GROUP_PROMPT
    note_start = src.index("# Deliberately WITHOUT the Bash-ceiling bullet")
    assert note_start < src.index('GROUP_PROMPT = """'), "the ruling must sit above the literal"
    note = src[note_start:src.index('GROUP_PROMPT = """')]
    assert "0 payload-gated timeouts" in note, "the note must carry the measurement"
    assert "BASH_CEILING_BULLET" in note, (
        "the note must say how to add it later: reuse the constant, not a copy")


# ---------------------------------------------------------------------------
# #4893: a review-area contract has to be authored with the cause declaration the
# reader shipped in #4281 already looks for.
#
# `promote._cause_declared_in` (scripts/automod/promote.py:3368, reached through
# `round_cause` at :3276 from both landing paths, :1862 and :2809) reads a cause
# class plus a cited `cause_corpus.jsonl` `case_id` off the round's spec or its
# bound item and appends `cause_class`/`cause_rows` to the `promoted` row. It
# shipped with no producer: measured 2026-12-05, 0 of 105,935 ledger rows carry
# the key and no OPEN backlog item declares the pair — the only two that declare
# one completely (#4281, #4802) are done — because no text anywhere tells the
# session writing a contract to write one.
#
# Triage's prompt is that text and the only place it can work. `ACCEPTANCE_CLAUSES`
# is emitted here (`render_prompt` builds on `M.PROMPT`), and no SKILL.md authors a
# contract at all: `git grep -l ACCEPTANCE_CLAUSES` over ~/obsidian/skills returns
# nothing, so the same instruction parked in a skill file would be read by nobody —
# which is why step (1) of the original item, naming
# `skills/automod-landability-triage/SKILL.md`, was moved here at triage.
# ---------------------------------------------------------------------------

CAUSE_HEAD = ("- **A review-area contract declares its cause class and cites its "
              "rows.**")


def _cause_rule(text: str) -> str:
    """The cause-declaration bullet of `text`, running to the next bullet.

    Read like `_ceiling_rule`: an assertion about what the prompt *instructs* means
    something only against the one instruction, not against 18,000 characters where
    a class name could turn up in any other sentence's prose.
    """
    assert CAUSE_HEAD in text, (
        "the triage prompt carries no cause-declaration rule at all")
    start = text.index(CAUSE_HEAD)
    tail = text[start + len(CAUSE_HEAD):]
    end = tail.find("\n- ")
    return text[start:start + len(CAUSE_HEAD) + (len(tail) if end == -1 else end)]


#: Two corpus rows, shaped like the real ones, one per class the tests resolve to.
_ROW_A = {"case_id": "cite-SM_20261205_000000-c1-path_outside_graded_tree",
          "cause_class": "graded_wrong_input"}
_ROW_B = {"case_id": "cite-SM_20261205_010101-c2-missing_node_file",
          "cause_class": "grader_defect"}


def test_the_prompt_names_its_trigger_and_both_halves_of_the_declaration():
    """Clause 1: the trigger, then the pair `promote._cause_declared_in` consumes.

    Both halves are pinned in one instruction because the reader demands both of the
    same text: `if not named or not cited: return {}`
    (`scripts/automod/promote.py:3381`). A rule that asked only for a class would
    keep the ledger at zero and read as if filers were simply not naming classes.
    """
    rule = _cause_rule(M.PROMPT)
    assert "scripts/automod/review*.py" in rule and "review_tools.py" in rule, \
        "the rule has to say which items it fires on, or it fires on none"
    assert "promote._cause_declared_in" in rule, \
        "and the reader it serves, so the form it wants is checkable"
    assert "review_cause.FIXED_CAUSES" in rule
    assert "eval/review_calibration/cause_corpus.jsonl" in rule and "case_id" in rule
    assert "ONE class" in rule and "AND cite" in rule, \
        "one class and at least one row, stated as one requirement"
    assert "whole-token" in rule, "an id that does not match whole cites nothing"


def test_the_classes_the_prompt_lists_are_the_ones_the_reader_accepts():
    """The five named classes plus `unknown`, and `unknown` only quoted.

    `_CAUSE_TOKEN` (`promote.py:3363`) matches the five as bare tokens because each
    carries an underscore, but `unknown` is an English word and counts only inside
    backticks — a filer told to write the word unquoted produces a declaration the
    reader silently ignores. Enumerating the classes here, rather than only naming
    the constant, is what makes that a test: adding a sixth class to
    `review_cause.FIXED_CAUSES` reddens this node until the instruction names it too.
    """
    from scripts.automod import review_cause as RC
    rule = _cause_rule(M.PROMPT)
    for cls in RC.FIXED_CAUSES:
        assert cls in rule, f"{cls} is accepted by the reader but never named to a filer"
    assert "`unknown`" in rule, "the one class that is an English word has to be quoted"
    assert "FIXED_CAUSES" in rule, "and name the authority, so a new class is findable"


def test_the_prompt_states_the_pairing_rule_the_reader_actually_applies():
    """Clause 2: the prose says what `cause = next(...)` does, and nothing stronger.

    The reader resolves several named classes by keeping the first that a cited row
    also carries, ELSE the first named (`promote.py:3384`). The fallback is the half
    a filer has to know: name one class and cite rows carrying a different one and
    the ledger records YOUR class, so the instruction says cite rows that carry the
    class you name. Both arms are run through the shipped function, not paraphrased,
    so prose that drifts from the code fails here instead of at the next gate.
    """
    from scripts.automod import promote as P
    from scripts.automod import review_cause as RC
    rule = _cause_rule(M.PROMPT)
    assert "first one a cited row also carries" in rule
    assert "falls back to the first named" in rule, \
        "the other arm, or the prose claims a citation always wins"

    both = (f"the clause is spec_ambiguity; the class fixed is grader_defect, rows "
            f"{_ROW_B['case_id']}")
    assert P._cause_declared_in(both, [_ROW_A, _ROW_B], RC.FIXED_CAUSES) == {
        "cause_class": "grader_defect", "cause_rows": [_ROW_B["case_id"]]}, \
        "a cited class does not outrank the classes the contract names"

    contradicted = f"the class fixed is spec_ambiguity, rows {_ROW_B['case_id']}"
    assert P._cause_declared_in(contradicted, [_ROW_A, _ROW_B], RC.FIXED_CAUSES) == {
        "cause_class": "spec_ambiguity", "cause_rows": [_ROW_B["case_id"]]}, \
        "with no named class matching a citation the reader keeps the first named"


def test_a_contract_written_as_the_prompt_instructs_feeds_the_shipped_reader():
    """The seam: the instruction, followed literally, produces a keyed ledger row.

    A clause line is written the way the bullet says — one class, one whole id — and
    handed to the function that writes the `promoted` row. This is the only test in
    the file that crosses the boundary the prompt exists to steer: nothing at the
    gate can observe a future round's `promoted` row, so satisfiability of the
    instruction against the real reader is what can be proved before landing.
    """
    from scripts.automod import promote as P
    from scripts.automod import review_cause as RC
    contract = (f"1. The review rung stops citing paths outside the graded tree; the "
                f"class fixed is graded_wrong_input, rows {_ROW_A['case_id']} "
                f"— tests/test_review_tools.py")
    assert P._cause_declared_in(contract, [_ROW_A, _ROW_B], RC.FIXED_CAUSES) == {
        "cause_class": "graded_wrong_input", "cause_rows": [_ROW_A["case_id"]]}
    # …and the same text with the citation dropped declares nothing, which is why the
    # bullet bars a class-only contract rather than preferring one.
    assert P._cause_declared_in(contract.replace(_ROW_A["case_id"], ""),
                                [_ROW_A, _ROW_B], RC.FIXED_CAUSES) == {}


def test_the_corpus_the_prompt_points_at_has_the_field_it_tells_filers_to_cite():
    """The prompt sends a filer to a file and a field; both have to exist.

    `_cause_declared_in` reads `case_id` off every row it is handed, and a corpus
    missing that key — or empty — would make the instruction unsatisfiable while
    every prompt-text assertion above stayed green.
    """
    from scripts.automod import review_cause as RC
    rows = [json.loads(ln) for ln in
            RC.CORPUS_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert rows, f"{RC.CORPUS_PATH} is empty: no contract could ever cite a row"
    assert all({"case_id", "cause_class"} <= set(r) for r in rows), \
        "a row without the field the prompt tells filers to cite"
    assert all(r["cause_class"] in RC.FIXED_CAUSES for r in rows), \
        "a row carrying a class the reader would not accept"


def test_the_cause_rule_reaches_the_prompt_not_only_a_skill_or_a_tail():
    """The instruction is in the text the worker is handed, not beside it.

    `PROMPT` is what `render_prompt` builds on, and the sweep/group prompts are other
    sessions: an edit landing in `PROMPT_TAIL` after `PROMPT` is assembled, or in a
    skill the loader never routes a contract-writing session to, changes no behaviour.
    """
    assert CAUSE_HEAD in M.PROMPT
    assert M.PROMPT.index(CAUSE_HEAD) < M.PROMPT.index("VERDICT: <one of")
    assert CAUSE_HEAD not in M.SWEEP_PROMPT and CAUSE_HEAD not in M.GROUP_PROMPT, \
        "this round was asked to teach the contract author, not every triage path"


def test_summarize_counts_retirements_separately(backlog_dir, tmp_path):
    for i in (60, 61, 62):
        write_item(backlog_dir, i)
    ledger = tmp_path / "l.jsonl"
    ledger.write_text("\n".join(json.dumps(
        {"event": "backlog_triage", "item_id": i, "verdict": v})
        for i, v in ((60, "stale"), (61, "already_done"), (62, "confirmed"))) + "\n")
    s = B.summarize(ledger)
    assert s["retired"] == 2 and s["confirmed"] == 1


# ---------------------------------------------------------------------------
# Board scoping
#
# The backlog is shared. Of 53 open items, 3 are Alfie (robot firmware) and 1
# sits on an Architecture board — legitimately out of scope for a
# self-modification pass. The `board` field says so for free, and spending an
# LLM turn per item to rediscover it is waste: verified against #38 "Alfie —
# Fix mecanum wheels behavior", where a full triage turn correctly concluded
# `not_code` from something the frontmatter already knew.
# ---------------------------------------------------------------------------

def test_only_the_lloyd_board_is_in_scope_by_default(backlog_dir, tmp_path):
    write_item(backlog_dir, 70, board="lloyd", days_old=100)
    write_item(backlog_dir, 71, board="alfie", days_old=300)
    write_item(backlog_dir, 72, board="Architecture", days_old=250)
    assert [i.id for i in B.open_items()] == [70]


def test_an_older_out_of_scope_item_does_not_get_selected(backlog_dir, tmp_path):
    """Oldest-first must not drag in another board's work."""
    write_item(backlog_dir, 80, board="lloyd", days_old=50)
    write_item(backlog_dir, 81, board="alfie", days_old=400)
    assert B.select_candidate(tmp_path / "none.jsonl").id == 80


def test_boards_none_means_everything(backlog_dir):
    write_item(backlog_dir, 90, board="lloyd")
    write_item(backlog_dir, 91, board="alfie")
    assert len(B.open_items(None)) == 2


def test_board_matching_is_case_insensitive(backlog_dir):
    write_item(backlog_dir, 100, board="Lloyd")
    assert [i.id for i in B.open_items()] == [100]


def test_an_item_with_no_board_is_out_of_scope(backlog_dir):
    """Absent board is not the same as Lloyd's board — say so explicitly."""
    write_item(backlog_dir, 110, board="")
    assert B.open_items() == []
    assert len(B.open_items(None)) == 1


def test_the_summary_names_the_boards_it_counted(backlog_dir, tmp_path):
    write_item(backlog_dir, 120, board="lloyd")
    write_item(backlog_dir, 121, board="alfie")
    s = B.summarize(tmp_path / "none.jsonl")
    assert s["boards"] == ["lloyd"] and s["open_items"] == 1


# ---------------------------------------------------------------------------
# Provenance: the prompt says where the item came from
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402

from scripts.automod import state as S  # noqa: E402
from workers.sources import _common as C  # noqa: E402


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(S, "LEDGER_PATH", path)
    return path


def _ev(ledger, **row):
    S.append_event(row, path=ledger)


def test_the_origin_block_names_who_filed_it_the_keep_prior_filings_and_findings(backlog_dir, ledger):
    write_item(backlog_dir, 7, status="done", name="Parent")
    body = "Do it.\n\n## Findings (round A)\n\n- x\n\n## Findings (triage B)\n\n- y\n"
    write_item(backlog_dir, 42, body=body, name="Child")
    _ev(ledger, event="backlog_triage", item_id=7, verdict="stale", spawned=[42], merged=[])
    _ev(ledger, event="backlog_group_triage", cluster_id="c-1", judged={"42": "keep", "43": "fold"})
    _ev(ledger, event="backlog_triage", item_id=42, verdict="incomplete", spawned=[601], merged=[])
    item = B.item_by_id(42)
    text = M.render_prompt(item, ledger=ledger)
    origin = text[text.index("<origin"):text.index("</origin>")]
    assert "filed by triage of #7 (stale)" in origin
    assert 'parent="#7 (done)"' in origin
    assert "group triage c-1 judged it `keep` on" in origin
    assert "earlier triages of this item filed or appended to: #601" in origin
    assert "2 Findings section(s)" in origin
    assert 'tags="backlog"' in origin


def test_a_human_item_says_so(backlog_dir, ledger):
    write_item(backlog_dir, 5)
    text = M.render_prompt(B.item_by_id(5), ledger=ledger)
    assert "a human's item, or a writer outside the loop" in text


def test_spawn_origin_reads_all_three_producers(ledger):
    _ev(ledger, event="backlog_implement", item_id=3, phase="finished", spawned=[30])
    _ev(ledger, event="arch_review", unit="doc:automod", verdict="stale", filed=[31])
    assert B.spawn_origin(ledger, 30)["by"] == "autocode"
    assert B.spawn_origin(ledger, 31) == {"by": "arch-review", "parent": "doc:automod",
                                          "ts": B.spawn_origin(ledger, 31)["ts"], "verdict": "stale"}
    assert B.spawn_origin(ledger, 99) is None


def test_prior_triage_spawned_keeps_ledger_order_and_skips_the_item_itself(ledger):
    _ev(ledger, event="backlog_triage", item_id=9, verdict="incomplete", spawned=[602, 9], merged=[])
    _ev(ledger, event="backlog_triage", item_id=9, verdict="stale", spawned=[601], merged=[602, 400])
    assert B.prior_triage_spawned(ledger, 9) == [602, 601, 400]


# ---------------------------------------------------------------------------
# The implement-pool depth gate
# ---------------------------------------------------------------------------

def _ready(backlog_dir, ledger, n, start=1000, **kw):
    for i in range(start, start + n):
        write_item(backlog_dir, i, status="up_next", name=f"ready {i}")
        _ev(ledger, event="backlog_triage", item_id=i, verdict="confirmed",
            acceptance=kw.get("acceptance", "it passes"))


class _QItem:
    def __init__(self, payload=None):
        self.payload = payload or {}


def _stub_turn(monkeypatch, verdict="unverifiable", acceptance="none"):
    async def turn(prompt, **kw):
        turn.calls.append(prompt)
        return {"text": f"VERDICT: {verdict}\nSURFACE: code\nCHECK: grep -n x app.py\nEVIDENCE: e\n"
                        f"ACCEPTANCE: {acceptance}\nSPAWNED: none\n",
                "session_id": "s", "stop_reason": "stop", "num_turns": 3, "errors": []}
    turn.calls = []
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    return turn


def test_with_holding_off_a_full_pool_pauses_single_triage_and_says_both_numbers(backlog_dir, ledger, monkeypatch):
    """The kill switch restores the 2026-09-13 gate exactly."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    turn = _stub_turn(monkeypatch)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40,
                                        "hold_confirmations": False})))
    assert out["status"] == "skipped"
    assert "single-item triage paused: 40 ready in up_next ≥ bound 40" in out["summary"]
    assert "0 items landed in 7 d, floor 40" in out["summary"]
    assert turn.calls == []
    assert [e for e in S.read_events(path=ledger) if e.get("item_id") == 7] == [], \
        "a skipped run is not a triage"
    assert B.select_candidate(ledger).id == 7, "the draft is still a candidate"


def test_items_autocode_would_not_take_do_not_fill_the_pool(backlog_dir, ledger, monkeypatch):
    _ready(backlog_dir, ledger, 39)
    _ready(backlog_dir, ledger, 3, start=2000, acceptance="human-only: .gitignore")
    for i in (3000, 3001):     # grouped members parked in up_next
        p = write_item(backlog_dir, i, status="up_next")
        B.update_frontmatter(p, {"group": 1})
        _ev(ledger, event="backlog_triage", item_id=i, verdict="confirmed", acceptance="x")
    write_item(backlog_dir, 7, days_old=300)
    turn = _stub_turn(monkeypatch)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 7
    assert len(turn.calls) == 1


def test_the_bound_is_the_floor_until_landings_exceed_it(ledger):
    now = datetime.now(timezone.utc).timestamp()
    for i, item in enumerate((1, 2, 3)):
        _ev(ledger, event="vault_land", ok=True, item_id=item, commit=f"c{i}")
    assert B.implement_pool_bound(ledger, floor=20, now=now + 1) == {
        "bound": 20, "floor": 20, "landed_items_7d": 3}
    assert B.implement_pool_bound(ledger, floor=2, now=now + 1)["bound"] == 3


def test_landed_items_are_distinct_items_not_rounds(ledger):
    """#487 landed several times in three days; a pool sized by rows is three
    times too deep."""
    for commit in ("a", "b", "c"):
        _ev(ledger, event="vault_land", ok=True, item_id=487, commit=commit)
    _ev(ledger, event="vault_land", ok=False, item_id=488, commit="d")
    _ev(ledger, event="backlog_implement", item_id=9, phase="finished", round_id="SM_1")
    _ev(ledger, event="promoted", round_id="SM_1", commit="sha1")
    _ev(ledger, event="settled", commit="sha1")
    assert B.landed_items_trailing(ledger, 7) == 2
    later = datetime.now(timezone.utc).timestamp() + 8 * 86400
    assert B.landed_items_trailing(ledger, 7, now=later) == 0


def test_group_triage_still_runs_under_a_full_pool(backlog_dir, ledger, monkeypatch):
    from scripts.automod import cluster as CL
    _ready(backlog_dir, ledger, 40)
    monkeypatch.setattr(B, "select_cluster", lambda *a, **k: ({"id": "c-9"}, ["m"]))
    monkeypatch.setattr(CL, "load_clusters", lambda *a, **k: {"clusters": []})

    async def group(item, cluster, members):
        return {"status": "success", "cluster_id": cluster["id"]}
    monkeypatch.setattr(M, "_execute_group", group)
    out = asyncio.run(M.execute(_QItem({"group_triage": True, "implement_pool_floor": 20})))
    assert out == {"status": "success", "cluster_id": "c-9"}


def test_the_floor_rides_in_the_payload():
    import inspect
    src = inspect.getsource(M.enqueue_if_due)
    assert '"implement_pool_floor"' in src and '"spawn_cap"' in src


# ---------------------------------------------------------------------------
# Held confirmations: the gate holds a verdict instead of pausing the pass
# ---------------------------------------------------------------------------

def _held(backlog_dir, ledger, iid, **kw):
    """An item triage confirmed into a full pool, exactly as `execute` leaves it."""
    path = write_item(backlog_dir, iid, name=f"held {iid}", **kw)
    B.record_verdict(B.load_item(path), "confirmed", "still real", acceptance="it passes", hold=True)
    _ev(ledger, event="backlog_triage", item_id=iid, verdict="confirmed",
        acceptance="it passes", held=True)
    return path


def _status(backlog_dir, iid):
    item = B.item_by_id(iid)
    return item.status, item.tags


def _activity(backlog_dir, iid):
    """An item's activity-log lines, oldest first — the surface a routed finding is
    supposed to leave its trace on."""
    item = B.item_by_id(iid)
    fm, _ = B._split_frontmatter(item.path.read_text(encoding="utf-8"))
    return [str(e) for e in (fm.get("activity_log") or [])]


def test_a_full_pool_holds_a_confirmation_instead_of_pausing(backlog_dir, ledger, monkeypatch):
    """The first cut returned before the turn and stopped retirements with the
    confirmations. Now the turn runs, and only the move into up_next waits."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    turn = _stub_turn(monkeypatch, verdict="confirmed", acceptance="it passes")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 7 and out["held"] is True
    assert "held: implement pool full" in out["summary"]
    assert len(turn.calls) == 1
    status, tags = _status(backlog_dir, 7)
    assert status == "draft" and B.HELD_TAG in tags
    row = [e for e in S.read_events(path=ledger) if e.get("item_id") == 7][-1]
    assert row["verdict"] == "confirmed" and row["held"] is True
    assert set(B.held_confirmations(ledger)) == {7}
    assert len(B.ready_confirmed(ledger)) == 40, "a held item does not deepen the pool"
    assert B.desired_statuses(ledger)[7][0] == "draft"
    assert B.reconcile_statuses(ledger) == [], "the reconciler leaves a held item where it is"
    assert "**Held:**" in B.item_by_id(7).path.read_text()


def test_a_full_pool_still_retires(backlog_dir, ledger, monkeypatch):
    """The reason the pass must keep running: stale and already_done were the
    loop's largest closer."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    _stub_turn(monkeypatch, verdict="stale", acceptance="-")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["closed"] is True and out["held"] is False
    assert B.item_by_id(7).status == "done"


def test_room_in_the_pool_confirms_straight_into_up_next(backlog_dir, ledger, monkeypatch):
    _ready(backlog_dir, ledger, 3)
    write_item(backlog_dir, 7, days_old=300)
    _stub_turn(monkeypatch, verdict="confirmed", acceptance="it passes")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["held"] is False
    status, tags = _status(backlog_dir, 7)
    assert status == "up_next" and B.HELD_TAG not in tags
    assert B.held_confirmations(ledger) == {}


def test_a_human_only_confirmation_is_never_held(backlog_dir, ledger, monkeypatch):
    """It never enters the pool anyway, so holding it would park it twice."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    _stub_turn(monkeypatch, verdict="confirmed", acceptance="human-only: .gitignore")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["held"] is False and B.held_confirmations(ledger) == {}


def test_a_human_only_confirmation_stays_in_draft_owed_to_owed_check(backlog_dir, ledger,
                                                                    monkeypatch):
    """09-27 to 09-28 every one of these was orphaned: triage moved it to
    `up_next`, the reconciler moved it back, and that move's take-back erased
    the `decide` entry — a triaged draft that no pool and no job would read."""
    from scripts.automod import owed as O
    _ready(backlog_dir, ledger, 3)
    write_item(backlog_dir, 7, days_old=300)
    _stub_turn(monkeypatch, verdict="confirmed", acceptance="human-only: .gitignore")
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert _status(backlog_dir, 7)[0] == "draft"
    B.reconcile_statuses(ledger)
    fm, _ = B._split_frontmatter(B.item_by_id(7).path.read_text())
    assert fm["status"] == "draft"
    assert [e["kind"] for e in O.entries_of(fm)] == ["decide"], "owed-check must still see it"


def test_a_move_to_draft_takes_back_only_what_was_tagged(backlog_dir, ledger):
    """The reconciler passes the tag on every move; the owed `decide` entry goes
    only with a real take-back (the tag on the item, or a move into the pool)."""
    from scripts.automod import owed as O
    write_item(backlog_dir, 7, days_old=3, status="up_next")
    path = B.item_by_id(7).path
    O.add_owed(path, ["decide this"], kind="decide")
    assert B.set_status(7, "draft", "not for the loop", remove_tags=(B.NEEDS_HUMAN_TAG,))
    assert O.entries_of(B._split_frontmatter(path.read_text())[0]), "untagged: kept"
    assert B.set_status(7, "up_next", "back in the pool", remove_tags=(B.NEEDS_HUMAN_TAG,))
    assert not O.entries_of(B._split_frontmatter(path.read_text())[0]), "into the pool: taken back"


def test_room_releases_held_items_oldest_first_and_only_as_many_as_fit(backlog_dir, ledger):
    _ready(backlog_dir, ledger, 2)
    for iid in (10, 11, 12):
        _held(backlog_dir, ledger, iid)
    out = B.release_held_confirmations(ledger, floor=3)
    assert [r["item_id"] for r in out] == [10] and out[0]["moved"] is True
    assert "2 ready < bound 3" in out[0]["reason"]
    status, tags = _status(backlog_dir, 10)
    assert status == "up_next" and B.HELD_TAG not in tags
    assert set(B.held_confirmations(ledger)) == {11, 12}
    assert [_status(backlog_dir, i)[0] for i in (11, 12)] == ["draft", "draft"]
    assert B.release_held_confirmations(ledger, floor=3) == [], "the pool is full again"
    assert {i.id for i, _ in B.ready_confirmed(ledger)} >= {10}
    assert B.reconcile_statuses(ledger) == [], "released and held items agree with the ledger"
    moves = [e for e in S.read_events(path=ledger) if e.get("event") == "status_moved"]
    assert [(m["item_id"], m["to"]) for m in moves] == [(10, "up_next")]


def test_a_held_item_moved_by_hand_is_released_where_it_stands(backlog_dir, ledger):
    """A human moving it is the decision; the reconciler must not undo it."""
    _ready(backlog_dir, ledger, 40)
    _held(backlog_dir, ledger, 10)
    assert B.set_status(10, "up_next", "by hand")
    moved = B.reconcile_statuses(ledger)
    assert all(m["item_id"] != 10 for m in moved)
    status, tags = _status(backlog_dir, 10)
    assert status == "up_next" and B.HELD_TAG not in tags
    assert B.held_confirmations(ledger) == {}
    rel = [e for e in S.read_events(path=ledger) if e.get("event") == "backlog_confirm_released"]
    assert rel[-1]["item_id"] == 10 and rel[-1]["moved"] is False


def test_switching_holding_off_releases_everything_so_nothing_strands(backlog_dir, ledger):
    _ready(backlog_dir, ledger, 40)
    for iid in (10, 11):
        _held(backlog_dir, ledger, iid)
    out = B.release_held_confirmations(ledger, floor=20, enabled=False)
    assert [r["item_id"] for r in out] == [10, 11]
    assert [_status(backlog_dir, i)[0] for i in (10, 11)] == ["up_next", "up_next"]


def test_a_later_confirmation_that_is_not_held_supersedes_the_hold(backlog_dir, ledger):
    _held(backlog_dir, ledger, 10)
    _ev(ledger, event="backlog_triage", item_id=10, verdict="confirmed", acceptance="a")
    assert B.held_confirmations(ledger) == {}
    assert B.desired_statuses(ledger)[10][0] == "up_next"


def test_triage_releases_room_before_it_triages(backlog_dir, ledger, monkeypatch):
    """A confirmation held on an earlier run enters the pool before this run
    adds another behind it."""
    _ready(backlog_dir, ledger, 1)
    _held(backlog_dir, ledger, 10, days_old=1)
    write_item(backlog_dir, 7, days_old=300)
    _stub_turn(monkeypatch)
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 5})))
    assert B.item_by_id(10).status == "up_next"


def test_holding_rides_in_the_payload():
    import inspect
    assert '"hold_confirmations"' in inspect.getsource(M.enqueue_if_due)


def test_autocode_housekeeping_releases_with_triages_floor(monkeypatch, tmp_path):
    """The path that still works with triage switched off."""
    from workers.sources import autocode as A
    seen = {}

    def release(ledger, **kw):
        seen.update(kw)
        return []
    monkeypatch.setattr(B, "release_held_confirmations", release)
    monkeypatch.setattr(A, "_source_cfg", lambda name: {"implement_pool_floor": 7,
                                                        "hold_confirmations": False}
                        if name == "autotriage" else {})
    for name in ("reap_abandoned_rounds",):
        monkeypatch.setattr(A, name, lambda *a, **k: [])
    monkeypatch.setattr(B, "close_settled_items", lambda *a, **k: [])
    monkeypatch.setattr(B, "unfold_spent_umbrellas", lambda *a, **k: [])
    monkeypatch.setattr(B, "retriage_spent_items", lambda *a, **k: [])
    monkeypatch.setattr(B, "reconcile_statuses", lambda *a, **k: [])
    monkeypatch.setattr(B, "expire_stale_spawns", lambda *a, **k: [])
    A._housekeeping({})
    assert seen == {"floor": 7, "enabled": False}


# ── a high item is picked up next (2026-09-16) ──────────────────────────────
#
# Alan: "I want to be able to submit a high priority backlog item and have it
# be picked up next." The tag has to beat every rule about the pile: the
# sweep batch, the cluster, the depth gate's pause and its hold.

def test_a_high_draft_is_confirmed_straight_into_up_next_over_a_full_pool(backlog_dir, ledger, monkeypatch):
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)                     # medium, older
    write_item(backlog_dir, 8, days_old=1, priority="high", name="Urgent thing")
    turn = _stub_turn(monkeypatch, verdict="confirmed", acceptance="it passes")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 8 and out["held"] is False
    assert len(turn.calls) == 1 and 'priority="high"' in turn.calls[0]
    status, tags = _status(backlog_dir, 8)
    assert status == "up_next" and B.HELD_TAG not in tags
    assert B.held_confirmations(ledger) == {}
    picked, _ = B.select_confirmed(ledger)
    assert picked.id == 8, "and the next round takes it ahead of the 40 already ready"


def test_a_high_draft_runs_before_a_sweep_batch_and_before_a_cluster(backlog_dir, ledger, monkeypatch):
    from scripts.automod import cluster as CL
    monkeypatch.setattr(B, "sweep_enabled", lambda: True)
    for i in (1, 2, 3):
        write_item(backlog_dir, i, days_old=200, name=f"Low {i}", priority="low")
    write_item(backlog_dir, 8, days_old=1, priority="high", name="Urgent thing")
    monkeypatch.setattr(CL, "load_clusters", lambda *a, **k: {"clusters": [
        {"id": "c1", "item_ids": [1, 2, 3], "duplicates": []}]})
    ran = {}

    async def fake_sweep(item, members):
        ran["sweep"] = [m.id for m in members]
        return {"status": "ok", "summary": "sweep"}

    async def fake_group(item, cluster, members):
        ran["group"] = [m.id for m in members]
        return {"status": "ok", "summary": "group"}
    monkeypatch.setattr(M, "_execute_sweep", fake_sweep)
    monkeypatch.setattr(M, "_execute_group", fake_group)
    turn = _stub_turn(monkeypatch, verdict="confirmed", acceptance="it passes")
    payload = {"group_triage": True, "sweep": True, "sweep_batch": 8, "implement_pool_floor": 40,
               "group_min_items": 2, "group_max_items": 4}
    out = asyncio.run(M.execute(_QItem(payload)))
    assert out["status"] == "success" and out["item_id"] == 8 and not ran, \
        "the high draft went first; neither the sweep nor the cluster ran"
    assert [i.id for i in B.sweep_pool(ledger)] == [1, 2, 3], "the sweep never reads a high item"
    # With the high one confirmed, the sweep resumes as before.
    out = asyncio.run(M.execute(_QItem(payload)))
    assert out["summary"] == "sweep" and ran["sweep"] == [1, 2, 3]
    assert len(turn.calls) == 1


def test_a_high_draft_is_triaged_even_when_holding_is_off_and_the_pool_is_full(backlog_dir, ledger, monkeypatch):
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 8, days_old=1, priority="high", name="Urgent thing")
    turn = _stub_turn(monkeypatch, verdict="confirmed", acceptance="it passes")
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40,
                                        "hold_confirmations": False})))
    assert out["status"] == "success" and out["item_id"] == 8 and len(turn.calls) == 1
    assert _status(backlog_dir, 8)[0] == "up_next"


# ---------------------------------------------------------------------------
# #3988 — a `mixed` surface that names no landable `~/lloyd` path is a lie about
# the route, and it is recorded on the only write surface both graders read.
#
# `surface` reaches the ledger verbatim from the turn (`workers/sources/
# autotriage.py`: `"surface": parsed["surface"]`), and `backlog.confirmed_verdicts`
# is exactly what `review.grade_vault` and `vault_round._vault_verdict_shortfall`
# consult. A `mixed` verdict whose clauses are all vault paths is therefore graded
# by NEITHER reader: the vault grader abstains on the surface ("the clauses are
# graded at the code gate") and, for the shape #3855 shows, no code round is ever
# opened, so there is no code gate either. Demoting the label at the record is what
# hands the next vault land to a grader that actually grades it.
# ---------------------------------------------------------------------------

def _stub_surface(monkeypatch, surface: str, clauses: list[str], verdict: str = "confirmed"):
    """A triage turn stating `surface` with a numbered ACCEPTANCE_CLAUSES block.

    The text path, not the finalizer object: this is the same fallback
    `_stub_turn` drives, and the guard has to sit on the record, not on one
    parser.
    """
    block = "\n".join(f"{i}. {c}" for i, c in enumerate(clauses, 1))

    async def turn(prompt, **kw):
        turn.calls.append(prompt)
        return {"text": f"VERDICT: {verdict}\nSURFACE: {surface}\n"
                        "CHECK: git grep -n SURFACES -- scripts/ app/ workers/\n"
                        "EVIDENCE: still reproduces at HEAD.\n"
                        "ACCEPTANCE: the guard is on the record path.\n"
                        f"ACCEPTANCE_CLAUSES:\n{block}\n"
                        "HUMAN_CLAUSES: none\nSPAWNED: none\n",
                "session_id": "s", "stop_reason": "stop", "num_turns": 3, "errors": []}
    turn.calls = []
    monkeypatch.setattr(C, "run_prompt_in_session", turn)
    return turn


def _triage_rows(ledger):
    return [e for e in S.read_events(path=ledger) if e.get("event") == "backlog_triage"]


#: Every clause of this contract is a prose edit to a vault file. This is #3855's
#: shape verbatim in kind: 5 clauses, all of them the one skill file, `mixed`, and
#: an `item_landed` row naming no round at all.
ALL_VAULT_CLAUSES = [
    "The curation step names the two new legs — "
    "`skills/nightly-reflection-knowledge-write/step-2a-ter-curation.md`.",
    "The retraction is appended to the owed register under `backlog/data/`.",
]
#: The same contract with one clause that a round could actually commit.
ONE_CODE_CLAUSE = ALL_VAULT_CLAUSES + [
    "The record-path guard lands in `scripts/automod/backlog.py` — tests/test_autotriage.py",
]


def test_a_mixed_verdict_whose_clauses_name_no_lloyd_path_is_recorded_vault(backlog_dir, ledger, monkeypatch):
    """#3988 clause 1: `mixed` is accepted only when a clause names a landable
    `~/lloyd` path; otherwise the record says `vault` and says why."""
    path = write_item(backlog_dir, 42, days_old=300)
    _stub_surface(monkeypatch, "mixed", ALL_VAULT_CLAUSES)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 42, out
    row = _triage_rows(ledger)[-1]
    assert row["verdict"] == "confirmed"
    assert row["surface"] == "vault", (
        "a `mixed` verdict with no code clause leaves both graders blind: the vault "
        "grader abstains on the label and no code round is ever opened")
    assert row["surface_stated"] == "mixed", "what the turn said stays readable"
    assert "no acceptance clause names a path" in row["surface_note"], row
    fm = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
    assert any("surface recorded as `vault`" in str(e) for e in fm["activity_log"]), \
        "the item's own triage record must state the demotion and its reason"


def test_one_clause_naming_a_lloyd_path_keeps_the_mixed_surface(backlog_dir, ledger, monkeypatch):
    """#3988 clause 2, the no-over-demote half: one landable code clause is what
    `mixed` means, so it survives — and the demotion never rewrites the clauses."""
    path = write_item(backlog_dir, 43, days_old=300)
    _stub_surface(monkeypatch, "mixed", ONE_CODE_CLAUSE)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 43, out
    row = _triage_rows(ledger)[-1]
    assert row["surface"] == "mixed", "a clause naming scripts/automod/backlog.py IS a code half"
    assert "surface_note" not in row and "surface_stated" not in row, \
        "an undemoted verdict writes no demotion keys at all"
    fm = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
    assert fm["acceptance_clauses"] == ONE_CODE_CLAUSE, \
        "the guard decides the label and never touches the contract"
    assert row["acceptance_clauses"] == ONE_CODE_CLAUSE


@pytest.mark.parametrize("surface", ["code", "frontend", "vault", "external"])
def test_the_other_four_surfaces_are_stored_exactly_as_parsed(backlog_dir, ledger, monkeypatch,
                                                             surface):
    """#3988 clause 2 again: the guard is one label wide. A `vault` verdict stays
    `vault` and a `code` verdict stays `code` even when every clause names a vault
    path — rewriting those is #3988 over-reaching, and a `code` item with vault-only
    clauses is a routing problem the gate reports, not a label to invent."""
    write_item(backlog_dir, 44, days_old=300)
    _stub_surface(monkeypatch, surface, ALL_VAULT_CLAUSES)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success" and out["item_id"] == 44, out
    row = _triage_rows(ledger)[-1]
    assert row["surface"] == surface, row
    assert "surface_note" not in row and "surface_stated" not in row


# ---------------------------------------------------------------------------
# #3992 clause 3: the run row names the item it triaged
# ---------------------------------------------------------------------------

def test_a_triage_verdict_names_the_item_it_was_about_in_the_run_row(
        backlog_dir, ledger, monkeypatch):
    """`runs.artifact_path` is `backlog#<candidate.id>` — the item that was triaged,
    never the session the verdict was read out of.

    This is the one source of the four that recorded no item reference anywhere: its
    2,131 successes in the 30-day window read on 2026-11-09 carried only
    `session_ids`/`scratchpad`/`num_turns` in meta, so nothing in the table tied a
    triage to the item it decided. `out["session_id"]` is a transcript handle and stays
    a separate key.
    """
    write_item(backlog_dir, 71)
    _stub_turn(monkeypatch, verdict="confirmed", acceptance="the check passes")

    out = asyncio.run(M.execute(_QItem({"group_triage": False,
                                        "implement_pool_floor": 40})))

    assert out["status"] == "success" and out["item_id"] == 71
    assert out["artifact_path"] == "backlog#71" == f"backlog#{out['item_id']}"
    assert out["session_id"] == "s" and out["session_id"] not in out["artifact_path"], (
        "the session id identifies where the verdict came from, not what it was about")


def test_the_unverifiable_branch_names_the_same_item(backlog_dir, ledger, monkeypatch):
    """A verdict of `unverifiable` is a success row like any other — the run did its
    work and annotated the item — so it names that item too. Retiring and non-retiring
    verdicts take different returns in the source and both carry the reference; a
    census that only counted `confirmed` rows would under-read the source again."""
    write_item(backlog_dir, 72)
    _stub_turn(monkeypatch, verdict="unverifiable")

    out = asyncio.run(M.execute(_QItem({"group_triage": False,
                                        "implement_pool_floor": 40})))

    assert out["status"] == "success" and out["verdict"] == "unverifiable"
    assert out["artifact_path"] == "backlog#72"


def test_a_retiring_verdict_on_a_red_carrier_is_recorded_as_not_closed(
        backlog_dir, ledger, monkeypatch):
    """The worker seam: a `stale` verdict on a carrier writes `closed: false` and the
    receipt's reading into the `backlog_triage` row, and the item stays open.

    `close` in the row was the turn's INTENTION, so the one route that reaches the
    board from a live worker said a carrier was retired while its `hand_run.receipt`
    still exited non-zero and the item sat in `draft` — the owed-check job and the
    outflow scorecard read that row, not the item. `workers.sources.autotriage` is a
    process boundary (`scripts.automod` runs in the round's python, the route in the
    worker), so the guard is tested across it here rather than only at the function.
    """
    path = backlog_dir / "4257-hand-run-carrier.md"
    path.write_text(
        "---\n" + yaml.dump({
            "status": "draft", "priority": "low", "board": "lloyd", "tags": ["backlog"],
            "created": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
            "hand_run": {"set": "agent-supervisord.service -> supervisord",
                         "cmd": "systemctl --user show -p ExecMainStartTimestamp agent-supervisord",
                         "receipt": "exit 1", "since": "2026-11-19T01:14:58Z"}})
        + "---\n\n# Hand-run carrier\n\nContract: run the command above.\n",
        encoding="utf-8")
    _stub_turn(monkeypatch, verdict="stale")

    out = asyncio.run(M.execute(_QItem({"group_triage": False,
                                        "implement_pool_floor": 40})))

    assert out["status"] == "success" and out["verdict"] == "stale"
    assert out["closed"] is False, "the run result still claimed the close"

    row = [r for r in S.read_events(path=ledger) if r.get("item_id") == 4257][-1]
    assert row["event"] == "backlog_triage" and row["closed"] is False, row
    assert "exit 1" in row["close_refused"] and "hand-run" in row["close_refused"], \
        row["close_refused"]
    assert B._split_frontmatter(path.read_text())[0]["status"] == "draft", \
        "the carrier closed anyway"


# ---------------------------------------------------------------------------
# #4804 — a routed finding may not come to rest in an inert item
# ---------------------------------------------------------------------------

import pathlib  # noqa: E402



def _stub_spawned(monkeypatch, verdict, spawned):
    """The turn files nothing new and cites `spawned` on `SPAWNED:` — the shape of a
    verdict that routes a finding to an item that already exists."""
    async def turn(prompt, **kw):
        return {"text": (f"VERDICT: {verdict}\nSURFACE: code\nCHECK: grep -n x app.py\n"
                         f"EVIDENCE: e\nACCEPTANCE: none\n"
                         f"SPAWNED: {', '.join(str(s) for s in spawned)}\n"),
                "session_id": "s", "stop_reason": "stop", "num_turns": 3, "errors": []}

    monkeypatch.setattr(C, "run_prompt_in_session", turn)


def _stub_write_surface(monkeypatch, backlog_dir, verdict, merge_into):
    """As `_stub_spawned`, but the turn performs the append through the MCP backlog
    writer first.

    The verifier's job is to catch what the triage turn's `backlog_write_task` call left
    on disk, so the pre-landing bytes have to be that writer's bytes —
    `agent_mcp.backlog._handle_write` with `description_mode="append"`, the handler behind
    the tool — and not a hand-written file that merely looks similar.

    That handler resolves its board through its OWN module-level `BACKLOG_DIR`
    (`agent_mcp/backlog.py:41`), which conftest's autouse guard does not patch: the guard
    moves `scripts.automod.backlog.BACKLOG_DIR`, the global the loop's writers and
    `refuse_live_board_write` are wired to, so an unpatched call here would append into
    the house vault's #4743 and #4804 rather than the fixture. `tests/test_backlog_id_collision.py::colliding_board`
    is the precedent for pointing both lanes at one dir; the board route's
    `_BACKLOG_DIR` is not wired because this stub only ever calls the MCP handler."""
    from agent_mcp import backlog as MCP

    monkeypatch.setattr(MCP, "BACKLOG_DIR", pathlib.Path(backlog_dir))

    async def turn(prompt, **kw):
        written = MCP._handle_write({"task_id": int(merge_into),
                                     "description_mode": "append",
                                     "description": "## Findings (autotriage)"})
        assert json.loads(written)["success"] is True, written
        return {"text": (f"VERDICT: {verdict}\nSURFACE: code\nCHECK: grep -n x app.py\n"
                         f"EVIDENCE: e\nACCEPTANCE: none\nSPAWNED: {merge_into}\n"),
                "session_id": "s", "stop_reason": "stop", "num_turns": 3, "errors": []}

    monkeypatch.setattr(C, "run_prompt_in_session", turn)


def _stub_created_spawn(monkeypatch, backlog_dir, verdict, name):
    """The turn files one new item through the MCP create route and cites its id.

    What makes an id a *spawn* is mechanical, not self-reported: `split_claimed` compares
    each cited id against the max id read before the turn (`B.max_item_id`), so a file that
    already exists is `merged` however young it looks, and only an id the turn itself
    minted is `spawned`. That is why this stub creates **during** the turn instead of
    writing a file up front — the claim under test is the quarantine on a freshly minted
    id, and the first cut of this node pre-wrote #41, which `split_claimed` therefore
    filed as a merge and the verifier armed on the ordinary pre-existing path.
    `agent_mcp.backlog.BACKLOG_DIR` is patched for the same reason as in
    `_stub_write_surface`: without it this create lands on the house board."""
    from agent_mcp import backlog as MCP

    monkeypatch.setattr(MCP, "BACKLOG_DIR", pathlib.Path(backlog_dir))

    async def turn(prompt, **kw):
        wrote = MCP._handle_write({"name": name, "description": "The handoff body.",
                                   "board": "lloyd", "tags": ["spawned-by-triage"]})
        payload = json.loads(wrote)
        assert payload["success"] is True, wrote
        assert payload["created"] is True, \
            f"a create the board folded into an existing item tests the merge door: {wrote}"
        # A `confirmed` carries a contract: one without is refused as no verdict
        # (`contractless_confirmation`), and this node is about the spawn, not that.
        acceptance = "grep -n x app.py finds nothing" if verdict == "confirmed" else "none"
        return {"text": (f"VERDICT: {verdict}\nSURFACE: code\nCHECK: grep -n x app.py\n"
                         f"EVIDENCE: e\nACCEPTANCE: {acceptance}\nSPAWNED: {payload['task_id']}\n"),
                "session_id": "s", "stop_reason": "stop", "num_turns": 3, "errors": []}

    monkeypatch.setattr(C, "run_prompt_in_session", turn)


def _rows(ledger):
    """Every ledger row in the fixture's file, oldest first."""
    return [json.loads(l) for l in pathlib.Path(ledger).read_text(encoding="utf-8")
            .splitlines() if l]


def _triage_row(ledger, iid):
    return next(r for r in _rows(ledger) if r.get("event") == "backlog_triage"
                and r.get("item_id") == iid)


def _triaged(ledger, iid, *, spent=False):
    """Ledger evidence that `iid` has been triaged — and, with `spent`, that its one
    unattended attempt was refused and the loop parked it `draft` for that reason. That
    is #4743's shape at the moment #4771's findings landed on it, and the parking
    `desired_statuses` re-derives from the ledger on every autocode poll."""
    conf = (datetime.now(timezone.utc) - timedelta(days=310)).isoformat()
    S.append_event({"event": "backlog_triage", "item_id": iid, "verdict": "confirmed",
                    "at": conf}, path=ledger)
    if spent:
        S.append_event({"event": "backlog_implement", "item_id": iid, "phase": "failed",
                        "outcome": "spent",
                        "at": (datetime.now(timezone.utc) - timedelta(days=309)).isoformat()},
                       path=ledger)


def _owed(backlog_dir, iid):
    """The owed entries on disk for one item — the tracked-ask half of a refusal."""
    from scripts.automod import owed as O
    path = next(pathlib.Path(backlog_dir).glob(f"{iid}-*.md"))
    fm, _ = B._split_frontmatter(path.read_text(encoding="utf-8"))
    return [e["what"] for e in O.entries_of(fm, derived=False)]




def test_a_finding_routed_onto_a_draft_item_re_opens_it(backlog_dir, ledger, monkeypatch):
    """#4771's survivors were appended onto #4743 while it sat `draft` — its one
    unattended attempt spent, a status `DISPATCH_STOPPING_STATUSES` excludes from the
    pool exactly as `done` does — and nothing re-told anyone the finding was live for 16
    hours. The verdict cites that target on `SPAWNED:` and the turn performs the append
    through `agent_mcp.backlog._handle_write`; the verifier moves the item into the pool
    and the ledger keeps it there against the next status poll."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="draft", name="The real owner")
    _triaged(ledger, 9, spent=True)
    assert B.desired_statuses(S.LEDGER_PATH)[9][0] == "draft", \
        "the fixture is the state the re-open has to beat: the pass wants it parked"
    _stub_write_surface(monkeypatch, backlog_dir, "stale", 9)
    out = asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    assert out["status"] == "success"
    # The append really landed on the fixture board, not on the house vault's copy of
    # the same id — the reason this stub patches `agent_mcp.backlog.BACKLOG_DIR` at all.
    assert "## Findings (autotriage)" in (backlog_dir / "9-the-real-owner.md").read_text(), \
        "the write surface the seam test claims to cross wrote somewhere else"

    assert _status(backlog_dir, 9)[0] == "up_next", \
        "the finding is on a file but not on a board"
    body = " ".join((backlog_dir / "9-the-real-owner.md").read_text(encoding="utf-8").split())
    assert "#7" in body, "the activity line must name the item that routed it here"
    assert "reopened" in body.lower(), body[-400:]
    # The arm has to outlive the pass that re-derives the parking from the ledger.
    assert B.desired_statuses(S.LEDGER_PATH)[9][0] == "up_next", \
        "the status pass still wants it parked, so the write would be undone"
    B.reconcile_statuses(S.LEDGER_PATH, None)
    assert _status(backlog_dir, 9)[0] == "up_next", \
        "the status pass undid the re-open on its first poll"


def test_a_paused_target_is_declined_and_booked_not_half_armed(backlog_dir, ledger,
                                                                monkeypatch):
    """#4804's acceptance names `paused` beside `draft`, and the measured answer for that
    arm is decline-plus-demand, never an arm.

    The mechanism, probed rather than reasoned about. `reopen_item` books its
    `phase: reopened` ledger row (`scripts/automod/backlog.py:6555`) *before* anything that
    can fail, and the two writers that would move or annotate the file — `set_status` and
    `note_item` — both look their target up through `open_items`, which keeps only
    `OPEN_STATUSES` = `PIPELINE_STATUSES - {"done"}` (`app/backlog_status.py:43,56`);
    `paused` is in none of those four, so neither can see the item by id. Running the arm
    here would therefore book a ledger row asserting a re-open over a file that stays
    `paused` and write no activity line at all — a receipt the next poll cannot correct.
    So the helper declines a `paused` target ahead of `reopen_item`, and this node pins
    that ordering four ways: no re-open row in the ledger for the target at all, no
    activity line, the file still `paused`, and the id under `findings_reopen_refused`
    rather than `findings_reopened`. What reaches a person instead is the owed entry on the
    target's own file — `add_owed` works by path, so unlike the note and the move it is not
    blinded by the status — the same queue that re-armed #4743 at 2026-12-02T18:04:12."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="paused", name="Parked owner")
    _triaged(ledger, 9, spent=True)
    _stub_spawned(monkeypatch, "stale", [9])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    row = _triage_row(ledger, 7)
    assert row["findings_reopened"] == [], "the naive arm would have booked this row"
    assert row["findings_reopen_refused"] == [9]
    assert _status(backlog_dir, 9)[0] == "paused", "the human's park was overwritten"
    assert not [r for r in _rows(ledger) if r.get("event") == "backlog_implement"
                and r.get("item_id") == 9 and r.get("phase") == "reopened"], \
        "a `reopened` row over a file that stayed `paused` is the false receipt the decline " \
        "runs ahead of `reopen_item` to prevent — the half-arm the first attempt shipped"
    assert "reopened" not in " ".join(_activity(backlog_dir, 9)), \
        "the note writer cannot reach a `paused` item by id, so any re-open wording here " \
        "would be prose asserting a move this writer never made"
    assert _owed(backlog_dir, 9) and "#7" in _owed(backlog_dir, 9)[0], \
        "the demand is the only thing here that reaches a person"


def test_a_target_queued_for_its_second_triage_is_left_in_that_pool(backlog_dir, ledger,
                                                                    monkeypatch):
    """The scoping premise, measured with the pool's own predicate rather than asserted.

    The mark is booked below and the state is then read through the same two functions the
    verifier consults: a `backlog_retriage` mark voids the verdict it carries — that voiding
    is what `triaged_ids` does with the mark — and with the verdict voided the item
    is a `draft` item with no verdict left on it, which is the shape `triage_pool` selects
    that decides whether a body gets read at all. It answers True here, so the appended
    finding has a reader and no arm is owed; arming it would be a status write on a file the
    ledger holds no current verdict for, and a demand would ask a person for what the next
    pass is about to do.

    So this node grades three absences — no status write, no refusal, no owed entry — which
    is also the only reading under which `findings_reopen_refused` keeps its meaning: a list
    that carried targets with readers could not be the "stranded, needs a person" list
    owed-check reads."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="draft", name="Queued owner")
    _triaged(ledger, 9)
    S.append_event({"event": "backlog_retriage", "item_id": 9, "round_id": "SM_X"},
                   path=ledger)
    _stub_spawned(monkeypatch, "stale", [9])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    assert _status(backlog_dir, 9)[0] == "draft", "armed anyway: the pass will undo it"
    row = _triage_row(ledger, 7)
    assert row["findings_reopened"] == [] and row["findings_reopen_refused"] == [], \
        "this target has a reader — the re-triage turn reads its body — so it is neither " \
        "re-armed nor refused; it is left in the pool that owns it"
    assert _owed(backlog_dir, 9) == [], \
        "a mark alone leaves the verdict on file and the next triage reads it, so an owed " \
        "demand here asks a person for something the machine is already about to do"
    verdicts = B.triaged_ids(S.LEDGER_PATH)
    assert 9 not in verdicts, \
        "the mark must void the verdict; if it does not, the skip rests on a verdict this " \
        "item still has, and the premise this node exists to check has changed"
    assert B.item_by_id(9).status == B.TRIAGE_POOL_STATUS, \
        "`triage_pool` selects an untriaged item only under this status; if the mark parked " \
        "it somewhere else, nothing will read the body and the silent pass-over below would " \
        "be the bug this node exists to catch"
    assert B.desired_statuses(S.LEDGER_PATH).get(9) is None, \
        "no verdict on the record after the mark, so the status pass has no opinion to wait on"
    assert not any("routed a surviving finding" in line for line in
                   _activity(backlog_dir, 9)), \
        "the pass-over is silent by design, and a note here would be the untracked prose " \
        "the owed entry exists to replace"


def test_a_never_triaged_draft_target_is_left_to_the_pool_that_reads_it(backlog_dir, ledger,
                                                                        monkeypatch):
    """The scoping call, pinned rather than asserted in a comment: a `draft` item with no
    terminal triage verdict is autotriage's OWN work — `triage_pool` selects an item
    exactly when it is untriaged and `draft`, so the finding is read on the next pass no
    matter what this verifier does.

    Two consequences, both graded here. Arming it would be a write the next status poll
    unwinds (no `reopen_item` row is possible: an untriaged item has no implement attempt
    on record) AND would hand the implement pool an item with no contract. So the verifier
    passes over it without even a note, and `findings_reopen_refused` stays empty because
    an empty refusal list is the true statement "there was nothing to refuse" — the owed
    queue is for a finding with no reader, and this one has one. If owed-check ever finds
    such a target stranded, this is the node to widen, and the refusal it books is the
    evidence that decides it."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="draft", name="Unread owner")
    _stub_spawned(monkeypatch, "stale", [9])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    assert _status(backlog_dir, 9)[0] == "draft"
    assert B.desired_statuses(S.LEDGER_PATH).get(9) is None, \
        "the pass has no opinion here, so the reason to leave it is pool ownership"
    assert _triage_row(ledger, 7)["findings_reopen_refused"] == [], \
        "a target with a reader is not a refusal"
    assert _owed(backlog_dir, 9) == [], \
        "an owed demand on a target the triage pool already reads is noise that trains a " \
        "reader to ignore the queue"


def test_a_cluster_verdict_re_opens_the_item_it_routes_onto(backlog_dir, ledger,
                                                            monkeypatch):
    """The second door, enforced where the cluster verdict is finalised. `_execute_group`
    is called directly — the same call `execute` makes — with a group verdict whose
    spawned/merged ids name a pre-existing `draft` target. An append
    (`description_mode="append"`) or a create the board merged into (`merged_into`) both
    report that id in `merged`, which is the only list the predicate reads."""
    for i in range(1000, 1004):
        write_item(backlog_dir, i, days_old=200, name=f"Old thing {i}")
    write_item(backlog_dir, 1004, days_old=200, status="draft", name="Draft owner")
    # `spent`, exactly as the single route's fixture: without an implement attempt on
    # record there is no spend for `reopen_item` to forgive, and the verifier refuses
    # rather than write an arm the next status poll unwinds.
    _triaged(ledger, 1004, spent=True)

    # `parse_group_verdict` takes `run["structured"]` — the finalizer's `GroupVerdict`,
    # whose per-item list sits under the key `items` and whose routing field is the
    # top-level `spawned` — and only degrades to the last `GROUP_VERDICTS:` block when that
    # is absent or unusable; `run["text"]` is read too, for the umbrella's `kept:` line. An
    # answer in the single-triage wire format parses to no verdicts at all, and
    # `_execute_group` then writes an INCOMPLETE row and returns early, so the assertions on
    # that row below are also the proof that the route under test actually ran.
    async def fake(prompt, **kw):
        return {"text": "GROUP_VERDICTS:\n"
                        + "".join(f"#{i} stale — nothing left to do\n" for i in range(1000, 1004)),
                "structured": {"items": [{"item_id": i, "verdict": "stale",
                                          "surface": "code",
                                          "evidence": "grep -n x app.py -> no hits",
                                          "duplicate_of": 0, "spawned": []}
                                         for i in range(1000, 1004)],
                               "umbrella": None,
                               "spawned": [1004], "notes": ""},
                "structured_error": "", "num_turns": 6, "session_id": "T-g",
                "session_file": None, "stop_reason": "stop", "errors": []}

    # `_execute_group` imports the turn runner function-locally from
    # `workers.sources._common`, so that module is the only object a patch reaches — and
    # this node needs one: conftest's guard wraps the real runner and refuses an unstubbed
    # call, because a triage test with no stub of its own once made a real model call that
    # could write the live backlog (#4813, from #4816).
    monkeypatch.setattr(C, "run_prompt_in_session", fake)

    cluster = {"id": "c1", "members": [1000, 1001, 1002, 1003], "kind": "text",
               "score": 0.6, "label": "stale cluster"}
    members = [i for i in B.all_items(None) if i.id in cluster["members"]]
    asyncio.run(M._execute_group(_QItem({}), cluster, members))

    assert _status(backlog_dir, 1004)[0] == "up_next"
    # The durability half, asserted for the cluster route and not only for the single
    # route: the file saying `up_next` is worth nothing if the next status pass still
    # re-derives `draft` from the spent attempt, which is what a bare write does.
    assert B.desired_statuses(S.LEDGER_PATH)[1004][0] == "up_next", \
        "the group verdict moved the file but booked no ledger row, so the pass parks it again"
    body = " ".join((backlog_dir / "1004-draft-owner.md").read_text(encoding="utf-8").split())
    assert "group triage c1" in body and "#1000" in body, \
        "the line must name the cluster and the members the finding came from"
    # The cluster's own row, not the item's: a reader of the ledger has to be able to
    # tell what the group verdict re-armed without opening every member file.
    grows = [r for r in _rows(ledger) if r.get("event") == "backlog_group_triage"
             and r.get("cluster_id") == "c1"]
    assert grows, "the group verdict wrote no ledger row"
    assert grows[-1]["findings_reopened"] == [1004], grows[-1]
    assert grows[-1]["findings_reopen_refused"] == [], grows[-1]


def test_the_triage_row_records_which_targets_it_re_opened(backlog_dir, ledger, monkeypatch):
    """The run row carries the re-open outcome per target, read from the row and not from
    the item: an id under `findings_reopened` was armed, one under
    `findings_reopen_refused` was left where it is and got an owed entry, and two empty
    lists mean every target was already dispatchable. Both arms go through a real
    verdict."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="draft", name="Draft owner")
    _triaged(ledger, 9, spent=True)
    write_item(backlog_dir, 11, days_old=300, status="up_next", name="Armed owner")
    write_item(backlog_dir, 21, days_old=300, status="done", name="Closed owner")
    _stub_spawned(monkeypatch, "stale", [9, 11, 21])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    row = _triage_row(ledger, 7)
    assert row["findings_reopened"] == [9], row
    assert row["findings_reopen_refused"] == [21], row
    assert _status(backlog_dir, 21)[0] == "done", "a closed target was forced open"
    assert any("#7" in w for w in _owed(backlog_dir, 21)), \
        "the refused target's finding has to be a tracked ask"

    # Empty lists are the answer "nothing was inert": an already-dispatchable target is
    # not reported as re-opened.
    write_item(backlog_dir, 8, days_old=290)
    _stub_spawned(monkeypatch, "stale", [11])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))
    row = _triage_row(ledger, 8)
    assert row["findings_reopened"] == [] and row["findings_reopen_refused"] == [], row


def test_a_triaged_target_with_no_attempt_on_record_is_booked_not_armed(backlog_dir, ledger,
                                                                        monkeypatch):
    """The second refusal arm, reached through a real verdict: a `draft` item that WAS
    confirmed — so it is past the triage pool's reader test and genuinely needs an arm —
    but has never had an implement attempt. `reopen_item` raises `ValueError` on exactly
    that record (`scripts/automod/backlog.py:6552`), because with no spend on file the
    ledger can hold no `phase: reopened` row, and `desired_statuses` would therefore still
    read the item as parked and walk a bare status write back on the next poll.

    So the refusal is booked rather than the arm attempted: `findings_reopen_refused`
    carries the id, an owed entry naming #7 lands on the target, the file stays `draft`,
    and no re-open row is written — `reopen_item` raises before it appends anything, which
    is the ordering this node pins from the other side of the `paused` node."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    write_item(backlog_dir, 9, days_old=300, status="draft", name="Unattempted owner")
    _triaged(ledger, 9)          # a confirmed verdict, and no implement row at all
    assert 9 in B.triaged_ids(S.LEDGER_PATH), \
        "the fixture must be past the reader test, or this node reaches the wrong arm"
    _stub_spawned(monkeypatch, "stale", [9])
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    row = _triage_row(ledger, 7)
    assert row["findings_reopened"] == [] and row["findings_reopen_refused"] == [9], row
    assert _status(backlog_dir, 9)[0] == "draft", "the status was moved without a ledger row"
    assert not [r for r in _rows(ledger) if r.get("event") == "backlog_implement"
                and r.get("item_id") == 9], "a re-open row was booked for an unattempted item"
    assert _owed(backlog_dir, 9) and "#7" in _owed(backlog_dir, 9)[0], \
        "a target this writer cannot arm still has to hand the finding to someone"


def test_an_item_the_verdict_created_is_still_left_to_the_pool_logic(backlog_dir, ledger,
                                                                     monkeypatch):
    """The predicate is about a target that already existed. A fresh spawn is `draft` by
    creation and the holding and pool logic arms it afterwards; re-arming it in the
    verifier would strip the implement pool's floor off an item the floor exists to hold.

    The create happens inside the stubbed turn, so the cited id sits above the pre-turn
    `max_item_id` and `split_claimed` files it as a spawn — the row's own `spawned` and
    `merged` lists below are the proof that this node reached the quarantine rather than
    the pre-existing path, which is what the first cut of this node did not do."""
    _ready(backlog_dir, ledger, 40)
    write_item(backlog_dir, 7, days_old=300)
    _stub_created_spawn(monkeypatch, backlog_dir, "confirmed",
                        "Fresh spawn minted by the triage turn")
    asyncio.run(M.execute(_QItem({"group_triage": False, "implement_pool_floor": 40})))

    row = _triage_row(ledger, 7)
    assert len(row["spawned"]) == 1 and row["merged"] == [], row
    new_id = row["spawned"][0]
    assert new_id > row["id_floor"], \
        "an id at or below the floor is a pre-existing target, and this node would be " \
        "testing the merge door while reading as the spawn quarantine"
    assert _status(backlog_dir, new_id)[0] == "draft", "the verifier armed a brand-new item"
    assert new_id not in row["findings_reopened"] + row["findings_reopen_refused"], \
        "a spawn is neither armed nor refused here; the pool logic owns it"


def test_the_verifier_only_moves_items_that_exist(ledger):
    assert M.reopen_for_routed_findings([4242], triaged_id=7) == {
        "reopened": [], "reopen_refused": []}


def test_the_verifier_names_a_target_it_will_not_re_arm(ledger, backlog_dir):
    """`done` is terminal for `B.set_status`/`_apply_status`, so this writer never forces
    a closed item open. The refusal is named, and the finding is booked as an owed entry
    on the target rather than left as prose."""
    write_item(backlog_dir, 21, days_old=300, status="done", name="Closed owner")
    assert M.reopen_for_routed_findings([21], triaged_id=7) == {
        "reopened": [], "reopen_refused": [21]}
    assert _status(backlog_dir, 21)[0] == "done"
    assert any("#7" in w for w in _owed(backlog_dir, 21))


def test_the_triage_prompt_states_the_target_predicate():
    step6 = M.PROMPT_HEAD[M.PROMPT_HEAD.index("6. **Put every finding where it will be"):]
    assert "dispatchable" in step6, step6
    assert "`up_next` or `in_progress`" in step6
    assert "merged_into" in step6
    assert "re-opened" in step6, "the prompt must name the re-open, not just the append"
    assert "never appended into and left inert" in step6, step6
    assert "terminal for the loop" in step6, "the done arm must not read like a re-open"
    assert "findings_reopen_refused" in step6 and "owed entry" in step6, \
        "the prompt has to say what becomes of a target the verifier declines"
    # One writer, not two. An instruction to move the status from inside the turn would
    # leave no `phase: reopened` row, and a target the turn had already moved reads as
    # dispatchable to the verifier — so `findings_reopened` would go empty on a run that
    # re-armed something, which is the reader-facing claim clause 4 makes.
    assert "Do not write that status yourself" in step6, step6
    assert "the re-open is the post-turn verifier's write" in step6, step6
    assert "walks the item back to `draft`" in step6, step6


def test_the_clause_prompt_forbids_the_fence_the_pin_rail_refuses():
    """#5249: a file-list fence on an item that changes a non-test `.py` has no
    satisfying diff, and the author has to be told that where the clause is
    written. `PROMPT` is the surface `render_prompt` builds on — a rule in
    `PROMPT_HEAD` or a skill the contract-writing session is never routed to
    changes no behaviour (`test_the_cause_rule_reaches_the_prompt_not_only_a_skill_or_a_tail`
    is the same claim for the cause rule).
    """
    head = "Never fence a diff to an explicit path list"
    assert head in M.PROMPT, "the rule must be in the prompt, not a tail beside it"
    rule = M.PROMPT[M.PROMPT.index(head):M.PROMPT.index(head) + 1200]
    assert "non-test `.py`" in rule, rule
    assert "scripts/automod/gate.py:3331" in rule, "it has to name the rail it conflicts with"
    # The satisfiable form is clause 3's own second half, which the fence had
    # buried: bound the tests, not the file list.
    assert "no assertion, tolerance, regex" in rule and "predating the round changes" in rule, rule
    assert M.PROMPT.index(head) < M.PROMPT.index("VERDICT: <one of")
    assert head not in M.SWEEP_PROMPT and head not in M.GROUP_PROMPT, \
        "this was asked to teach the contract author, not every triage path"

