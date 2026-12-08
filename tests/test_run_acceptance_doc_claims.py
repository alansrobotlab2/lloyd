"""#4709: the acceptance prose names the evidence each check type is graded on.

`app/run_acceptance.py` used to say the whole grade is taken "against the run's
own dispatch record … never against what the final text says it did" — six lines
below its own `regex` example — while `scripts/autoresearch/judge.py`'s
`_match_check` binds `text = trace.get("final_text", "")` and grades `contains`
and `regex` off it. `architecture/autonomy.md` carried the same false whole-grade
claim in its acceptance section. Both now state the split, and these tests hold
them to the grader: the two groupings are read out of `judge.py`'s own
`TOOL_BEHAVIOUR_CHECKS` and `CHECK_TYPES` at import, so adding a check type or
dropping a sentence in a rewrite fails here instead of in a 3am read of the doc.

The behavioural nodes are the other side of the same contract: they run the real
`_match_check`, so the prose cannot drift from the function it describes in
either direction.
"""
from __future__ import annotations

import ast
from pathlib import Path

from app.run_acceptance import BOOKKEEPING_TOOLS
from scripts.autoresearch.judge import (
    CHECK_TYPES,
    NOT_MEASURABLE,
    TOOL_BEHAVIOUR_CHECKS,
    _match_check,
)

ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = ROOT / "app" / "run_acceptance.py"
ARCH_PATH = ROOT / "architecture" / "autonomy.md"

#: The two prose checks an acceptance block can still carry after the task
#: linter. `find_all` is graded off `final_text` too, but
#: `app.run_acceptance.acceptance_problems` refuses it on a run grade, which is
#: why the module docstring names it in the same breath rather than as a third
#: usable check.
PROSE_CHECK_TYPES = sorted(set(CHECK_TYPES) - set(TOOL_BEHAVIOUR_CHECKS) - {"find_all"})

#: The whole-grade claim, as each of the two documents used to word it. The
#: fragment is the one that sits wholly on a single line: the shipped sentence
#: wrapped between "never" and "against", so the item's own grep
#: (`never.*against what the final text says it did`) returned nothing before the
#: fix as well as after it and could not have gated anything.
WHOLE_GRADE_CLAIMS = (
    "final text says it did",
    "never over what its text says it did",
)

# ── the wording this file replaced, kept as the control that the guards fire ──
OLD_MODULE_DOC = """Grade an autonomy run against the acceptance its task declares (#623).

and the finished run is graded by `scripts/autoresearch/judge.py`'s objective
layer against the run's own dispatch record — the tool calls the harness
actually dispatched, collected off the event stream by `DispatchTrace` — never
against what the final text says it did. The trace is stamped
`tool_trace_authoritative`, so "I ran Bash" with no Bash dispatch fails
`tool_called: Bash`.
"""

OLD_ARCH_SECTION = """**A declared acceptance is graded, and decides nothing yet (#623).** A task may
carry an `acceptance:` block — `objective_checks` drawn only from
`scripts/autoresearch/judge.py`'s `CHECK_TYPES`, plus `rubric` names — and
`app/run_acceptance.py` grades every successful run against it with the judge's
deterministic layer, over the run's own dispatch record (`tool_trace_authoritative`,
hook-refused calls filed as denied), never over what its text says it did. The
grade rides on the run's `meta`.
"""


def _flat(text: str) -> str:
    """Collapse the docs' hard wrapping so a phrase spans lines the way prose does."""
    return " ".join(text.split()).casefold()


def _module_doc(source: str) -> str:
    node = ast.parse(source)
    doc = ast.get_docstring(node)
    assert doc, "app/run_acceptance.py has no module docstring to hold to account"
    return doc


def _paragraphs(doc: str) -> list[str]:
    return [_flat(p) for p in doc.split("\n\n") if p.strip()]


#: The module docstring as #5003 found it: the two-evidence split stated
#: correctly, the graded BLOCK not. It has a `final_text` paragraph, so only the
#: #5003 guards below can fire on it — which is what makes them guards and not
#: decoration.
PRE_5003_MODULE_DOC = """Grade an autonomy run against the acceptance its task declares (#623).

**`final_text`.** `contains` and `regex` are graded by `judge._match_check` off
the trace's `final_text`, and `find_all` is measured off `final_text` too, so the
pattern must name a token the task's own `SKILL.md` mandates. A run that did the
work and described it in other words is graded `graded_fail`, and that is a
phrasing miss, not false completion.

**Dispatch record.** `tool_called`, `tool_not_called`, `attempt_not_made`,
`max_tool_calls`, `artifact_written`, `no_invented_required_arg`,
`required_arg_used` are graded off the run's own dispatch record with no prose
fallback, so an unmeasurable one is `not_measurable` and never a pass.
"""


def _acceptance_section(arch: str) -> str:
    """The one architecture paragraph about the declared-acceptance grade."""
    start = arch.find("**A declared acceptance is graded")
    assert start >= 0, "architecture/autonomy.md lost its acceptance paragraph"
    end = arch.find("\n\n", start)
    return arch[start: end if end > 0 else len(arch)]


def _doc_defects(doc: str) -> list[str]:
    """Every way the module docstring fails the contract, as readable strings."""
    paras = _paragraphs(doc)
    dispatch = " ".join(p for p in paras if "dispatch record" in p)
    final_text = " ".join(p for p in paras if "final_text" in p)
    flat = _flat(doc)
    defects: list[str] = []

    for claim in WHOLE_GRADE_CLAIMS:
        if claim in flat:
            defects.append(f"the whole-grade claim {claim!r} is still asserted")
    if not dispatch:
        defects.append("no paragraph says what is graded off the dispatch record")
    if not final_text:
        defects.append("no paragraph says what is graded off final_text")
    for name in sorted(TOOL_BEHAVIOUR_CHECKS):
        if name not in dispatch:
            defects.append(f"{name} is not named in the dispatch-record paragraph")
    for name in PROSE_CHECK_TYPES:
        if name not in final_text:
            defects.append(f"{name} is not named in the final_text paragraph")
    if "find_all" not in final_text:
        defects.append("find_all is not placed with final_text, so the grouping "
                       "reads as a claim about every remaining check type")
    # Clause 3: a prose pattern is only sound on a mandated token, so a
    # prose-only graded_fail is a phrasing miss and not a false completion.
    if "mandat" not in final_text or "skill.md" not in final_text:
        defects.append("the final_text paragraph does not require a token the "
                       "task's own SKILL.md mandates")
    # Clause 5 of #5003: the paragraph has to name the block it reads, because
    # `terminal_text` is a DIFFERENT block (#1507) and the two only stay apart
    # while the prose says so. `BOOKKEEPING_TOOLS` is read from the module, so a
    # tool added to the walk without documenting it fails here.
    if "acceptance_text" not in final_text:
        defects.append("the final_text paragraph does not name acceptance_text "
                       "as the function that picks the graded block")
    for name in sorted(BOOKKEEPING_TOOLS):
        if name.lower() not in final_text:
            defects.append(f"{name} is not named in the final_text paragraph, so "
                           "the bookkeeping the walk skips is undocumented")
    if "terminal_text" not in final_text:
        defects.append("nothing says terminal_text keeps reading the true last "
                       "block, so the graded block and the sentinel's block read "
                       "as one thing")
    if "#1507" not in final_text:
        defects.append("the widened block is not tied to #1507, the reason the "
                       "sentinel and the record stay on the last block")
    if "phrasing" not in flat or "graded_fail" not in flat:
        defects.append("nothing says a prose-only graded_fail is a phrasing miss")
    if "false completion" not in flat:
        defects.append("nothing says a prose-only graded_fail is not false completion")
    # Clause 4: the no-prose-fallback rule for tool-behaviour checks survives.
    if "prose" not in dispatch:
        defects.append("the dispatch-record paragraph dropped the prose rule")
    if not any(k in dispatch for k in ("fallback", "not evidence")):
        defects.append("the dispatch-record paragraph no longer says prose is "
                       "not evidence a tool ran")
    if "not_measurable" not in dispatch:
        defects.append("the dispatch-record paragraph does not say an "
                       "unmeasurable tool-behaviour check is never a pass")
    return defects


def _arch_defects(section: str) -> list[str]:
    """The same contract, as the architecture page must state it."""
    flat = _flat(section)
    defects = [f"the whole-grade claim {claim!r} is still asserted"
               for claim in WHOLE_GRADE_CLAIMS if claim in flat]
    for needle, why in (
        ("dispatch record", "does not name the dispatch-record group"),
        ("tool_behaviour_checks", "does not name TOOL_BEHAVIOUR_CHECKS"),
        ("final_text", "does not name final_text"),
        ("contains", "does not name contains"),
        ("regex", "does not name regex"),
        ("mandat", "does not require a mandated token"),
        ("phrasing", "does not call a prose miss a phrasing miss"),
        ("false completion", "does not distinguish a phrasing miss from false completion"),
    ):
        if needle not in flat:
            defects.append(f"the acceptance section {why}")
    return defects


# ── clause 1: the whole-grade claim is gone, from both documents ──────────────
def test_neither_document_still_claims_the_grade_ignores_the_final_text():
    source = MODULE_PATH.read_text(encoding="utf-8")
    arch = ARCH_PATH.read_text(encoding="utf-8")
    assert "final text says it did" not in source, (
        "app/run_acceptance.py re-asserts that the grade is never taken against "
        "the final text, which `_match_check` contradicts"
    )
    assert "never over what its text says it did" not in arch, (
        "architecture/autonomy.md re-asserts the same claim the module docstring "
        "was corrected for"
    )


# ── clauses 2-4: the module docstring states the real contract ────────────────
def test_the_module_docstring_names_both_evidence_groups_and_the_prose_rule():
    defects = _doc_defects(_module_doc(MODULE_PATH.read_text(encoding="utf-8")))
    assert defects == [], "run_acceptance's docstring drifted from judge.py: " + "; ".join(defects)


def test_the_docstring_offers_only_real_check_types_in_its_example():
    """The example block is what a task author copies, so it cannot invent a type."""
    doc = _module_doc(MODULE_PATH.read_text(encoding="utf-8"))
    named = {line.split("type:")[1].split(",")[0].strip()
             for line in doc.splitlines() if "type:" in line}
    assert named, "the docstring no longer shows an example check"
    assert named <= set(CHECK_TYPES), f"example checks name types the judge has: {sorted(named - set(CHECK_TYPES))}"


# ── clause 5: the architecture section carries the same split ─────────────────
def test_the_architecture_acceptance_section_states_the_same_split():
    defects = _arch_defects(_acceptance_section(ARCH_PATH.read_text(encoding="utf-8")))
    assert defects == [], "architecture/autonomy.md drifted: " + "; ".join(defects)


# ── the guards can fail: they reject the wording they replaced ────────────────
def test_the_guards_reject_the_wording_they_were_written_against():
    module_defects = _doc_defects(OLD_MODULE_DOC)
    assert any("whole-grade claim" in d for d in module_defects), module_defects
    assert "no paragraph says what is graded off final_text" in module_defects, module_defects
    assert any("is not named in the dispatch-record paragraph" in d
               for d in module_defects), module_defects
    assert any("dropped the prose rule" in d for d in module_defects), module_defects

    pre_5003 = _doc_defects(PRE_5003_MODULE_DOC)
    assert "the final_text paragraph does not name acceptance_text as the " \
           "function that picks the graded block" in pre_5003, pre_5003
    assert any("is not named in the final_text paragraph, so the bookkeeping" in d
               for d in pre_5003), pre_5003
    assert any("#1507" in d for d in pre_5003), pre_5003

    arch_defects = _arch_defects(OLD_ARCH_SECTION)
    assert any("whole-grade claim" in d for d in arch_defects), arch_defects
    assert "the acceptance section does not name final_text" in arch_defects, arch_defects


def test_the_groupings_are_the_grader_sets_and_not_a_second_list():
    """The docstring is held to `judge.py`, so a new check type cannot go undocumented.

    Adding a type to `TOOL_BEHAVIOUR_CHECKS` makes the node above demand it by
    name in the dispatch-record paragraph; adding one outside it makes this node
    ask for a decision about which evidence it reads. Either way the prose and
    the grader move together or the suite goes red.
    """
    assert PROSE_CHECK_TYPES == ["contains", "regex"], (
        f"judge.py now carries {sorted(set(CHECK_TYPES) - set(TOOL_BEHAVIOUR_CHECKS))} "
        "outside TOOL_BEHAVIOUR_CHECKS: say in the docstring which evidence the new "
        "one reads before relaxing this"
    )
    assert len(TOOL_BEHAVIOUR_CHECKS) == 7, (
        "TOOL_BEHAVIOUR_CHECKS changed size; 'tool_called and its six siblings' in "
        "architecture/autonomy.md and the module docstring's list are both claims now"
    )


# ── the other side of the seam: what the prose claims the grader actually does ─
def test_contains_and_regex_are_graded_off_final_text_and_not_the_dispatch_record():
    """The claim the corrected docstring makes, run through the real `_match_check`."""
    trace = {
        "final_text": "wrote 12 entries; newly dangling 1, 28/807 dangling",
        "tool_calls": [{"name": "Bash", "writes": []}],
        "tool_trace_authoritative": True,
    }
    assert _match_check({"type": "contains", "value": "newly dangling 1"}, trace) is True
    assert _match_check({"type": "regex", "value": r"newly[\s_-]?dangling"}, trace) is True
    # The dispatch record naming the token is not what a prose check reads: the
    # same trace with the token only in a write target fails the check.
    wrote_it = {**trace, "final_text": "all done",
                "tool_calls": [{"name": "Write", "writes": ["newly_dangling.md"]}]}
    assert _match_check({"type": "contains", "value": "newly_dangling"}, wrote_it) is False


def test_a_tool_behaviour_check_never_falls_back_to_prose():
    """The half the rewrite must keep: prose is not evidence a tool ran (#416)."""
    no_record = {"final_text": "I ran Bash and wrote the entries"}
    assert _match_check({"type": "tool_called", "value": "Bash"}, no_record) is NOT_MEASURABLE
    stamped = {"final_text": "I ran Bash", "tool_calls": [], "denied_calls": [],
               "tool_trace_authoritative": True}
    assert _match_check({"type": "tool_called", "value": "Bash"}, stamped) is False
