"""The `LLOYD_DELIVERY=0` mute has exactly one exemption, and four files describe it.

`deliver()` skips a planned channel while muted unless that channel is `note`
(`app/delivery.py`: `if d.muted and ch != "note":`), so a test run journals the
decision and still writes the next-session note while sending no toast, no push
and no chat message. Keeping that exemption is Alan's ruling
(`architecture/ambient-context-injection.md`), not this repo's; removing it is a
behaviour change and nothing here licenses it.

Until this file the prose contradicted the code in three places, all quoting the
same wrong sentence in different words: `app/delivery.py`'s module docstring said
the mute "sends nothing on any " + "channel", `architecture/assistant.md` said it
"sends on no " + "channel", and the comment above the `setenv` in
`tests/conftest.py` said the same as the page. All three now carry one
formulation — the mute skips every planned channel except `note` — and this file
holds them to it. The two ban-listed sentences and the two canary literals below
are built by concatenation for that reason: a file that quotes the thing it
forbids is a hit for its own sweep, which is how `tests/test_daily_note_stamp_docstring.py`
spells its dead module name.

Every assertion extracts a claim from prose and compares it to the tree, so what
fails is drift and not a reworded sentence, and each extraction proves it found
something: an empty regex match and a correct document look identical otherwise.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DELIVERY = ROOT / "app" / "delivery.py"
PAGE = ROOT / "architecture" / "assistant.md"
INJECTION_PAGE = ROOT / "architecture" / "ambient-context-injection.md"
CONFTEST = ROOT / "tests" / "conftest.py"
BEHAVIOUR_TEST = ROOT / "tests" / "unit" / "test_delivery.py"

#: The two sentences this round deletes. Concatenated so this file is not itself
#: a hit for the sweep below, which walks the same paths `git grep` does.
FALSE_ANY_CHANNEL = "sends nothing on any " + "channel"
FALSE_NO_CHANNEL = "sends on no " + "channel"

#: The one formulation all four surfaces now use, in `deliver()`'s own words.
EXEMPTION = "skips every planned channel except `note`"

#: The skip as the code writes it, and as the docstring has to keep describing.
SKIP_CONDITION = 'd.muted and ch != "note"'

#: A test that cleared the mute would send a real toast, page a real phone and
#: write a real note into the live store, because `app.delivery._channels_on()`
#: treats an unset `LLOYD_DELIVERY` as ON, not off. Two spellings, one rule.
DELENV_MUTE = re.compile(
    r"delenv\(\s*(?:delivery\.)?MUTE_ENV\b"
    r"""|delenv\(\s*["']LLOYD_DELIVERY["']"""
)

#: Canaries for the detector above, each assembled so this file's own text stays
#: clean. The third is what a legitimate unmute looks like (`setenv`, not
#: `delenv`) and must NOT match: `tests/unit/test_delivery.py` uses it.
CANARY_ATTR = "monkeypatch.delenv(" + "delivery.MUTE_ENV)"
CANARY_NAME = 'monkeypatch.delenv("LLOYD_' + 'DELIVERY")'
CANARY_SETENV = 'monkeypatch.setenv(delivery.MUTE_ENV, "1")'


def _flat(path: Path) -> str:
    """The file with its line wrapping folded away.

    Every claim here is a sentence, and these files wrap sentences at ~80
    columns; matching a phrase against raw text would pin the wrap, not the claim.
    """
    return " ".join(path.read_text(encoding="utf-8").split())


def _comment_block_above(path: Path, needle: str) -> str:
    """The contiguous `#` lines sitting directly above the first line holding `needle`."""
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = next((i for i, ln in enumerate(lines) if needle in ln), None)
    assert idx is not None, f"{path.relative_to(ROOT)} no longer holds {needle!r}"
    block: list[str] = []
    for i in range(idx - 1, -1, -1):
        stripped = lines[i].strip()
        if not stripped.startswith("#"):
            break
        block.append(stripped.lstrip("# ").rstrip())
    assert block, f"no comment above {needle!r} in {path.relative_to(ROOT)}"
    return " ".join(reversed(block))


def test_the_delivery_docstring_describes_the_mute_as_the_code_has_it():
    """Clause 1: the module docstring states the exemption, and the wrong sentence is gone."""
    assert FALSE_ANY_CHANNEL not in DELIVERY.read_text(encoding="utf-8"), (
        "app/delivery.py still tells a reader the mute sends on every channel")
    tree = ast.parse(DELIVERY.read_text(encoding="utf-8"))
    doc = ast.get_docstring(tree)
    assert doc and "Tests:" in doc, "app/delivery.py lost its module docstring or its Tests block"
    flat = " ".join(doc.split())
    assert EXEMPTION in flat, flat
    assert "the note is still sent and journaled" in flat, (
        "the docstring names the exempt channel but no longer says what the mute "
        "does leave running, which is the half a test author acts on")


def test_the_code_the_docstring_describes_is_still_the_code():
    """The falsifier under the docstring claim: `deliver()` still skips on that one condition.

    Without this the docstring test greens while the exemption moves underneath it.
    If this fails, the exemption changed — and that is Alan's ruling to make, not a
    docstring edit to paper over.
    """
    src = DELIVERY.read_text(encoding="utf-8")
    fn = next((n for n in ast.parse(src).body
               if isinstance(n, ast.FunctionDef) and n.name == "deliver"), None)
    assert fn, "app/delivery.py no longer defines deliver() at module level"
    conditions = {ast.get_source_segment(src, node.test)
                  for node in ast.walk(fn) if isinstance(node, ast.If)}
    assert SKIP_CONDITION in conditions, (
        "deliver() no longer guards the mute with `if d.muted and ch != \"note\":`, "
        f"so the exemption every surface in this file pins has moved: {sorted(conditions)}")


def test_the_assistant_page_states_the_note_still_gets_its_copy():
    """Clause 2: `architecture/assistant.md` says the note channel is not silenced."""
    page = PAGE.read_text(encoding="utf-8")
    assert FALSE_NO_CHANNEL not in page, "assistant.md still claims the test mute sends on nothing"
    flat = " ".join(page.split())
    assert EXEMPTION in flat, flat
    assert "the note still gets its copy" in flat, (
        "the page names the exempt channel but stopped saying the note is delivered")


def test_the_conftest_comment_names_the_note_exemption():
    """Clause 3: the comment above the mute's `setenv` describes what the mute leaves running."""
    assert FALSE_NO_CHANNEL not in CONFTEST.read_text(encoding="utf-8"), (
        "tests/conftest.py still tells its reader that nothing is sent under test")
    block = _comment_block_above(CONFTEST, 'monkeypatch.setenv("LLOYD_DELIVERY", "0")')
    assert EXEMPTION in block, block
    assert "note" in block, block


def test_the_ruling_stays_written_on_the_page_that_holds_it():
    """The page that owns the ruling keeps it, so this file cannot drift off the decision.

    `architecture/ambient-context-injection.md` was fixed by #5097 and needs no edit
    here; it is pinned because it is the fourth surface, and the only one that says
    whose ruling the exemption is.
    """
    flat = _flat(INJECTION_PAGE)
    assert EXEMPTION in flat, (
        "the page that records the exemption no longer states it as the code has it")
    assert "test_muted_sends_only_the_note_and_journals" in flat, (
        "the page stopped naming the test that pins the behaviour it rules on")


def test_neither_wrong_sentence_survives_where_the_acceptance_check_greps():
    """The acceptance check as a test: `git grep 'on no channel' -- architecture/ tests/` is empty.

    Scoped to the two trees the check names, and including this file, which is why
    the ban-list constants are concatenated.
    """
    prose = sorted((ROOT / "architecture").glob("*.md")) + sorted((ROOT / "tests").rglob("*.py"))
    assert len(prose) > 50, f"only {len(prose)} files swept — the glob is wrong, not clean"
    hits = [p.relative_to(ROOT).as_posix() for p in prose
            if FALSE_ANY_CHANNEL in (t := p.read_text(encoding="utf-8", errors="replace"))
            or FALSE_NO_CHANNEL in t]
    assert not hits, f"the mute is still described as silencing everything in: {hits}"


def test_no_test_file_unmutes_delivery_with_a_delenv():
    """Clause 4's second half: nothing clears `LLOYD_DELIVERY`, because the default is ON.

    `delenv` is not a neutral un-set here. `_channels_on()` reads an unset
    `LLOYD_DELIVERY` as channels on, so a test that deletes the autouse value
    delivers to the real desk and the real phone while the suite runs.
    """
    hits = [p.relative_to(ROOT).as_posix()
            for p in sorted((ROOT / "tests").rglob("*.py"))
            if DELENV_MUTE.search(p.read_text(encoding="utf-8", errors="replace"))]
    assert not hits, f"a test clears the delivery mute and would send for real: {hits}"


def test_the_delenv_detector_can_fail():
    """The proof the sweep above is not a regex that matches nothing."""
    assert DELENV_MUTE.search(CANARY_ATTR)
    assert DELENV_MUTE.search(CANARY_NAME)
    assert not DELENV_MUTE.search(CANARY_SETENV), (
        "the detector fires on `setenv`, which is how a test legitimately unmutes")


def test_the_behaviour_pin_keeps_its_assertions():
    """Clause 4's first half: the behaviour test still pins a muted run to exactly one send.

    This round changes prose only. If those two assertions move, the exemption moved,
    and the prose this file holds has to be re-written from the new code.
    """
    src = BEHAVIOUR_TEST.read_text(encoding="utf-8")
    assert 'assert d.muted and calls == ["note"]' in src, (
        "tests/unit/test_delivery.py no longer pins a muted run to the note alone")
    assert 'assert d.sent == {"desk": False, "note": True}' in src, (
        "tests/unit/test_delivery.py no longer pins that the desk channel stayed unsent")
