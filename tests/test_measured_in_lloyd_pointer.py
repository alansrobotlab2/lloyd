"""#2554 — the `Measured in Lloyd` convention reaches a CLOSING actor, not just a writer.

`~/obsidian/knowledge/KNOWLEDGE_SCHEMA.md:107` defines `## Measured in Lloyd`: the one
optional section a knowledge note gains when the backlog item it filed closes and a
dated measurement artifact exists for it. Since it landed (vault `0050139c`, 2026-10-08
15:41) no qualifying closure has written one, and the reason is structural rather than
laziness, measured on the base of this round (`git grep` at 5096c448):

    git grep -n KNOWLEDGE_SCHEMA -- scripts/automod/          -> 0 lines
    git grep -n "knowledge/" -- workers/sources/autocode.py   -> 0 lines
    grep -c 'Measured in Lloyd' skills/automod-change-own-code/SKILL.md  -> 0
    grep -c 'KNOWLEDGE_SCHEMA'  skills/automod-change-own-code/SKILL.md  -> 0

So the entry sits only on the surfaces a note AUTHOR loads, and a closing session meets
the string only when some item body happens to quote it. That last clause is what makes
it a convention with no writer: a scan of the live `~/lloyd-data/sessions` on 2026-10-11
(2666 `*_review_*`, 635 `*_autocode_*`, 574 `*_boardsteward_*` session files) found 38,
24 and 2 files mentioning `KNOWLEDGE_SCHEMA`, and every `messages[0]` hit was a quoted
artifact arriving with an item that named the schema — `20260924_103823_review_8dce`
carries the #872 okf_taxonomy docstring, `20260924_114913_autocode_658b` carries #431's
split-item text, `20261008_142009_boardsteward_eec4` carries #2438's own acceptance
line. Nothing loads the rule on its own.

The fix is a POINTER, at the two surfaces a closing actor actually loads: one
trigger-bearing line in `skills/automod-change-own-code/SKILL.md`, and the schema path
inside the closure turn's `final_schema_prompt` (pinned in
`tests/test_backlog_unattended.py`). A pointer, deliberately — `#431` ruled the writer
Prose Rules must be INLINED rather than pointed at
(`tests/test_prose_rules_contract.py`), because a ban-list has to be held across every
sentence as it is written. This rule fires at one decision — does this closure warrant a
section? — so a trigger plus a path is executable there, and the section's placement,
citation and carry-across rules stay single-sourced in the schema, which is also what
keeps the two surfaces from drifting apart from a rule they cannot both own.

What is NOT pinned here, because no test can: whether a closing session that sees the
pointer then consults the entry. Zero qualifying closures had occurred when this round
was filed, so the payoff is measured after landing by owed-check, not by a node below.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

VAULT = Path.home() / "obsidian"
pytestmark = pytest.mark.skipif(not VAULT.is_dir(), reason="no vault on this box")

SKILL = VAULT / "skills/automod-change-own-code/SKILL.md"
SCHEMA = VAULT / "knowledge/KNOWLEDGE_SCHEMA.md"

#: The heading form, with its `##`. Distinct from the bare phrase the pointer carries:
#: a note that HAS a section carries the heading as a line of its own, and `knowledge/`
#: is where grep -rl finds one. The pointer must name the rule without posing as a note
#: that has it.
HEADING = "## Measured in Lloyd"

#: A note CARRIES an instance of the section only when the heading is a line of its own.
#: The rule's owning file, `knowledge/KNOWLEDGE_SCHEMA.md`, holds the string too — as its
#: own heading `### `## Measured in Lloyd`` (that exact form is pinned by name in
#: tests/test_prose_rules_contract.py). Matching the substring made the single source read
#: as an instance of itself, and the 2026-10-11 triage's `grep -rl` sweep duly reported it
#: as one of "the three notes that carry the heading", so that carrier set was never the
#: set of notes that have a section.
INSTANCE = re.compile(r"^##\s+Measured in Lloyd\s*$")

#: The vault commit that recorded the convention: `0050139c`, 2026-10-08 15:41:07 -0700,
#: "Record the `## Measured in Lloyd` convention in KNOWLEDGE_SCHEMA.md (#2438)". A
#: heading whose write predates it is #1164 residue — the writes the entry exists to
#: describe — so the exemption is a date cut taken from the note's own history, not a
#: name that has to be kept current by hand.
CONVENTION_COMMIT = "0050139c"

#: The two notes whose heading arrived before that commit, per
#: test_the_residue_carriers_are_the_two_pre_convention_writes: the Tolan source note
#: (`04277b23`, 2026-10-03 22:16) and the self-question research note (`e8f7a0f5`,
#: 2026-10-07 01:47).
RESIDUE_CARRIERS = {
    ("knowledge/research/2026-09-24-self-question-retrieval-drafting-recall-queries-"
     "from-an-agen.md"),
    ("knowledge/youtube/AI_Engineer/20260915-tolan-voice-first-ai-companion-"
     "paula-dozsa-tolan.md"),
}

#: Operative sentences of the schema entry, quoted from its own text. A pointer states
#: WHEN the rule applies and WHERE it lives; carrying any of these would put a second
#: copy of a rule into a file that cannot maintain it.
NOT_IN_A_POINTER = (
    "open questions",                           # the placement rule's anchor heading
    "closing commit",                           # the citation rule's triple
    "never retro-fit",                          # the no-sweep rule
    "two measured ideas, two sections",         # the one-per-technique rule
)


def _text(path: Path) -> str:
    assert path.is_file(), f"{path} is not there; this pin has no subject"
    return path.read_text(encoding="utf-8")


def _pointer_lines(text: str) -> list[str]:
    """Every line of the skill that names the convention. Self-scoping, so the test
    cannot pass by pointing at some other paragraph."""
    return [ln for ln in text.splitlines() if "Measured in Lloyd" in ln]


def _vault_git(*args: str) -> str:
    """One git call against the live vault.

    The vault is the corpus these pins read and its history is what decides a section's
    origin, so a git failure is reported rather than absorbed — `_retro_fit` refuses on an
    unknown origin, which is the loud outcome. `subprocess` over `git -C ~/obsidian` is
    how tests/test_prose_rules_contract.py already reads the same tree, and under the gate
    `~/obsidian` is symlinked to the real vault (`worktree.ensure_round_home`), so this
    resolves there exactly as it does here.
    """
    proc = subprocess.run(("git", "-C", str(VAULT), *args),
                          capture_output=True, text=True)
    assert proc.returncode == 0, (
        f"`git -C ~/obsidian {' '.join(args)}` exited {proc.returncode}: "
        f"{proc.stderr.strip()[:200]!r}. The no-retro-fit pin is decided by vault "
        "provenance, so it cannot be answered without git.")
    return proc.stdout.strip()


def _carriers() -> list[Path]:
    """Every note under `knowledge/` carrying an instance of the section."""
    return sorted(p for p in (VAULT / "knowledge").rglob("*.md")
                  if any(INSTANCE.match(ln) for ln in _text(p).splitlines()))


def _rel(path: Path) -> str:
    return path.relative_to(VAULT).as_posix()


def _section(text: str) -> str:
    """The section's own text: its heading line through to the next `## ` heading."""
    keep, out = False, []
    for line in text.splitlines():
        if keep and line.startswith("## "):
            break
        keep = keep or bool(INSTANCE.match(line))
        if keep:
            out.append(line)
    return "\n".join(out)


def _heading_write(rel_path: str) -> tuple[str, int, str]:
    """(short sha, committer unix time, full message) of the most recent vault commit
    that changed how many times `## Measured in Lloyd` appears in that note — in practice,
    the write that put the section there. `git log -S` fires on a change of count, so an
    edit that rewords the body and leaves the heading alone does not move it.
    """
    line = _vault_git("log", "-1", "-S", HEADING, "--format=%h%x1f%ct%x1f%B",
                      "--", rel_path)
    assert line, f"no vault commit ever changed a `## Measured in Lloyd` count in {rel_path}"
    sha, _, rest = line.partition("\x1f")
    ts_txt, _, message = rest.partition("\x1f")
    return sha, int(ts_txt), message


def _convention_ts() -> int:
    """Committer time of the convention's own commit, as a unix timestamp."""
    return int(_vault_git("log", "-1", "--format=%ct", CONVENTION_COMMIT))


def _retro_fit(rel_path: str, text: str) -> str | None:
    """Why this carrier is not a legitimate write, or None when it is one.

    Two origins are legitimate, and the schema names both. Before `0050139c` the rule did
    not exist, so a heading written earlier is the #1164 residue the entry was written to
    describe. After it the Trigger is "the backlog item the note filed closes", and such a
    write is recognisable by exactly what the Trigger says: the commit that wrote the
    heading names an item, and the section cites that same item as the one it closed.

    A maintenance sweep is the refused case. It has no closing item whose number belongs
    in the note, so its commit names the round that ran it while the section names the
    idea it "helpfully" marked, and the two sets of numbers do not intersect.
    """
    sha, ts, message = _heading_write(rel_path)
    if ts < _convention_ts():
        return None
    written = set(re.findall(r"#(\d+)", message))
    cited = set(re.findall(r"#(\d+)", _section(text)))
    if written & cited:
        return None
    return (f"{rel_path}: its heading arrived in {sha} "
            f"({message.splitlines()[0][:72]!r}), whose message names "
            f"{sorted(written) or 'no backlog item'} while the section cites "
            f"{sorted(cited) or 'nothing'}. A `## Measured in Lloyd` written into a note "
            "by work other than the closure of the item the section records is the "
            "retro-fit the convention forbids. To land one legitimately, cite the closing "
            "item's number in the section and name that same number in the vault commit.")


def _schema_rel() -> str:
    """`SCHEMA`'s vault-relative path, read off the constant instead of recomputed.

    `_rel` walks a path back to `VAULT`, and the temp-vault nodes patch `VAULT` while
    `SCHEMA` stays the import-time constant it is, so subtracting the defining file has to
    work with `SCHEMA` outside the patched tree. In that tree no such path is ever named, so
    the subtraction is a no-op there and the live vault is the only one it acts on.
    """
    return "/".join(SCHEMA.parts[-2:])


def _expected_carriers() -> set[str]:
    """Every note under `knowledge/` whose vault history has moved the heading count.

    One pickaxe call is the whole expected set, and it is the set because it is the only one
    that maintains itself: a count goes red at the next qualifying closure, and a hand-kept
    roster is what made the original snapshot red at base `8525c8ab`. History gains a member
    on its own the moment a fifth closure writes a section, so no edit here is ever owed.

    `-S` counts the SUBSTRING, which is why the rule's own file is subtracted:
    `knowledge/KNOWLEDGE_SCHEMA.md` defines the heading as `### `## Measured in Lloyd``, so
    its history moves the count without that note ever carrying an instance of the section —
    the same trap `INSTANCE` exists to dodge. It goes by the module's `SCHEMA` object, not by
    a spelled-out path, so nothing here is a carrier roster in disguise.
    """
    # `core.quotePath=false`, because git otherwise escapes every non-ASCII name it lists and
    # an escaped `"knowledge/…\303\251.md"` would read as a path that is not on disk.
    out = _vault_git("-c", "core.quotePath=false", "log", "--format=", "--name-only",
                     "-S", HEADING, "--", "knowledge/")
    named = {line.strip() for line in out.splitlines() if line.strip()}
    assert named, (
        f"`git -C ~/obsidian log -S {HEADING!r} -- knowledge/` named no path at all, so "
        "there is no expected carrier set to check and this pin would pass on nothing")
    return named - {_schema_rel()}


def _lost_carriers(expected: set[str], live: set[str]) -> list[str]:
    """One message per note history credits and `_carriers()` no longer finds, in the words
    that fit the way it left.

    Two exits exist and a reader has to tell them apart before touching anything, so each
    gets its own message and its own lookup, and neither borrows the other's vocabulary —
    the same split #5142 made inside `_residue_drift`, for the same reason.
    """
    out = []
    for rel in sorted(expected - live):
        sha, _ts, message = _heading_write(rel)
        origin = f"{sha} ({message.splitlines()[0][:72]!r})"
        if (VAULT / rel).is_file():
            out.append(
                f"`{HEADING}` is no longer in `{rel}`, a note vault history credits with "
                f"carrying it — the last commit to move its count is {origin}. The heading "
                "was deleted from that carrier: the note is still on disk and now records no "
                "measurement. Do not restore it from here — the schema says an absent section "
                "is the correct state for an unmeasured idea, so first say who removed it. A "
                "`runs` row whose `meta_json` names `measured_section_lost` would mean the "
                "digest rewrite dropped the section, and since that flag has exactly one "
                "writer, no such row means the removal came from elsewhere — take the "
                f"removing commit from vault history: `git -C ~/obsidian log -S{HEADING!r} "
                f"-- {rel}`.")
        else:
            out.append(
                f"vault history credits `{rel}` with carrying `{HEADING}` — the last commit "
                f"to move its count is {origin} — but that path is not on disk. The note "
                "itself was deleted or renamed, so no note still here lost anything: the "
                "measurement went with the file. Tell the two apart with "
                f"`git -C ~/obsidian log --follow --name-status -- {rel}` — a later name "
                "there is the note living under a new path, and no later name means the note "
                "is gone.")
    return out


def test_the_closing_skill_names_the_convention_and_where_it_lives():
    """Clause 1: a closing round reading `automod-change-own-code` meets the rule's
    name, its trigger, and the path that holds the rule.

    `grep -c 'Measured in Lloyd'` on this skill was 0 at filing, which is the whole
    premise: the surface the round is told to load never mentions the one thing a
    closure can owe a note.
    """
    lines = _pointer_lines(_text(SKILL))
    assert lines, (
        "the closure skill never mentions the `Measured in Lloyd` convention, so a "
        "round that closes a note-filed item is never told the rule exists")
    named = [ln for ln in lines if "knowledge/KNOWLEDGE_SCHEMA.md" in ln]
    assert named, (
        f"the skill names the convention without saying where the rule lives: {lines}")
    line = " ".join(named)
    # The trigger must be ONE sentence carrying BOTH halves and their conjunction.
    # Testing the tokens against the whole bullet was the hole here: the bold opener
    # says "A closing can owe…", so a trigger sentence naming only the artifact half
    # kept every separate token assertion green while telling a closer half a rule.
    trigger = [sent for sent in re.split(r"(?<=[.!?])\s+", line)
               if "clos" in sent.lower() and "dated measurement" in sent.lower()]
    assert trigger, (
        "no single sentence of the pointer states the whole trigger — that the item "
        "the note filed is closing AND that a dated measurement artifact exists for "
        f"it. The rule fires on the conjunction, so a pointer naming one half "
        f"authorises a section on one half: {line}")
    assert re.search(r"\bAND\b|\band\b", trigger[0]), (
        "the trigger sentence carries both halves but not as a conjunction, so a "
        f"closer cannot tell from it whether one alone is enough: {trigger[0]}")


def test_the_skill_line_is_a_pointer_and_not_a_second_copy_of_the_rule():
    """Clause 1's other half: it adds the trigger and the path, and NOTHING else.

    The entry is one rule with one owner. Duplicating its placement, citation or
    carry-across text into a skill would buy drift, and it would also quietly answer
    #431's ruling in the wrong direction — that ruling banned inlining for rules a
    writer must hold across every sentence, and the answer to it is that this rule
    fires at one decision, not that a second copy is fine.
    """
    line = " ".join(_pointer_lines(_text(SKILL)))
    assert line, "no pointer line exists, so there is nothing to check for a copy"
    lowered = line.lower()
    copied = [frag for frag in NOT_IN_A_POINTER if frag in lowered]
    assert copied == [], (
        f"the pointer carries the rule's own text ({copied}); the placement, "
        f"citation, carry-across and no-retro-fit rules stay in the schema alone")
    # And the single source really is single: the entry is still in the schema, once.
    assert _text(SCHEMA).count("Measured in Lloyd") == 1, (
        "the schema no longer holds exactly one copy of the convention, so 'the "
        "pointer points at the single source' is no longer true either")


def test_no_file_in_knowledge_gained_the_section_heading():
    """Clause 4: no retro-fit. A section may arrive only with the work that measured the
    idea, never from a sweep over notes that already exist.

    The convention's own last bullet says an absent section is the correct state for an
    unmeasured idea, so a round that repoints a citation must not sweep notes to
    "helpfully" add one. This is the pin that refuses it.

    As filed it was a three-name snapshot of `knowledge/`, taken at triage 2026-10-11, and
    the snapshot rather than the rule is what went red at base `8525c8ab`, where the sweep
    returned four paths. One of them, `knowledge/KNOWLEDGE_SCHEMA.md`, is the rule's
    DEFINITION (`### `## Measured in Lloyd``) and has never carried an instance of the
    section — `INSTANCE` is here to stop counting it. The fourth,
    `knowledge/thinking-effort-per-job-class-2026-10-11.md`, gained the section on
    2026-10-11 in vault commit `cd565534` ("#2576: report the class table, the two-run
    ladder and the prefix-cache price"), 71 minutes after `a3bf00c4` created the note from
    the same item's measurement work: the closure of #2576 answering the pointer #2554
    planted, which is the outcome the convention exists to produce, not the sweep this node
    refuses.

    A hand-kept name-list cannot make that distinction, and it reddens the suite at every
    further qualifying closure until someone re-cuts the list — which is how this item came
    to exist. So the pin now decides origin, the thing the list was standing in for:
    `_retro_fit` exempts a heading written before the convention commit `0050139c` and
    requires every heading written after it to arrive in a commit whose message names the
    item the section cites. `test_the_residue_carriers_are_the_two_pre_convention_writes`
    holds the history the exemption rests on.
    """
    offenders = [msg for path in _carriers()
                 if (msg := _retro_fit(_rel(path), _text(path)))]
    assert offenders == [], "\n".join(offenders)


def _residue_drift(residue: set[str]) -> str:
    """Which way `residue` moved off `RESIDUE_CARRIERS`, in the words that fit that way.

    Set equality is symmetric, so until #5124's owed-check one sentence covered both
    directions and a heading deleted from a carrier got blamed on the date cut in
    `_retro_fit` — a function with no part in that defect. Each branch below carries one
    direction and the lookups belonging to it, and names none belonging to the other.
    """
    gone = sorted(RESIDUE_CARRIERS - residue)
    gained = sorted(residue - RESIDUE_CARRIERS)
    out = []
    if gone:
        out.append(
            f"`{HEADING}` is no longer in a pre-convention carrier: {gone}. The heading "
            "was deleted from that note, or the note itself was deleted or renamed — "
            "either way the carrier set lost a member it had. Decide who did it from the "
            "job queue first: a `runs` row whose `meta_json` names "
            "`measured_section_lost` would say the digest rewrite dropped the section, "
            "and since that flag has exactly one writer, no such row means the removal "
            f"came from elsewhere — take the removing commit from vault history: "
            f"`git -C ~/obsidian log -S{HEADING!r} -- <path>`.")
    if gained:
        out.append(
            f"the pre-convention set gained {gained}, which is not one of the two #1164 "
            "residue writes, so the date cut in `_retro_fit` exempts something else now: "
            f"either `{CONVENTION_COMMIT}` no longer marks the commit that recorded the "
            "convention, or a heading arrived with a backdated committer date. "
            f"Pre-convention carriers now: {sorted(residue)}.")
    return "\n".join(out)


def test_the_residue_carriers_are_the_two_pre_convention_writes():
    """The exemption's factual basis is fixed history, and this is what notices if it
    stops being fixed — and it says WHICH way, because the two directions are different
    defects with different lookups.

    `0050139c` recorded the convention on 2026-10-08 15:41, and exactly two notes already
    had a section: the Tolan source note (`04277b23`, 2026-10-03 22:16, "#2159 (#1164
    residue): record the measured rejection in the Tolan source note") and the
    self-question research note (`e8f7a0f5`, 2026-10-07 01:47, "#2336 Mark the measured
    rejection in the self-question research note"). Those are the writes the entry names as
    its own motivation for "never retro-fit".

    A MEMBER THAT APPEARED is the date cut moving. Vault history only grows at the end, so
    a third member here is not a normal event: it means the convention's own commit moved,
    or a heading was committed with a backdated date — and either way the date cut in
    `_retro_fit` is no longer the exemption it claims to be, which is the thing worth a red
    test.

    A MISSING member is not that. It means the `## Measured in Lloyd` heading was deleted
    from one of the two pre-convention carriers, so that note carries no section any more,
    and the lookups are elsewhere: a `runs` row whose `meta_json` names
    `measured_section_lost` says the digest rewrite itself dropped the heading, and the
    ABSENCE of such a row is the signal that matters — it says the removal came from a
    writer outside that rewrite, so the next stop is vault history for the commit that
    deleted the heading (`git -C ~/obsidian log -S"## Measured in Lloyd" -- <path>`).

    The node stays even though the digest worker gained its own guard, because that guard
    (`_measured_section_lost`, `workers/sources/youtube_digest.py:773`) compares HEAD's
    copy (`_git_head_text`, `:697`) only while rewriting a digest note — its single call
    site is `:1367` — so a heading deleted and committed by any other writer is outside
    its reach, and outside every other node here:
    `test_the_measured_section_is_never_retro_fitted` iterates `_carriers()`, which can
    only pass judgement on a heading it still finds.
    """
    residue = {_rel(p) for p in _carriers()
               if _heading_write(_rel(p))[1] < _convention_ts()}
    assert residue == RESIDUE_CARRIERS, _residue_drift(residue)


def test_a_missing_residue_carrier_is_reported_as_a_deleted_heading(monkeypatch):
    """The MISSING direction, driven for real: take one of the two live carriers out of
    `_carriers()` and read what the node actually raises.

    The patch is the only stand-in a deleted heading has, because `_carriers()` rglobs the
    live vault and removing a heading there would be editing somebody's note. So the
    fixture first asserts the victim IS a carrier today — otherwise the patch hides
    nothing, the set never changes, and the node would be a green-looking driver with no
    failure behind it — and what is asserted is the raised message, not a helper's return
    value.
    """
    # `sys.modules[__name__]`, not the dotted name: pytest imports this file by PATH, so
    # importing `tests.test_measured_in_lloyd_pointer` hands back a second module object
    # and the patch lands on globals the node never reads.
    mine = sys.modules[__name__]
    victim = next(p for p in RESIDUE_CARRIERS if "tolan" in p)
    real_carriers = mine._carriers
    assert victim in {_rel(p) for p in real_carriers()}, (
        f"fixture: {victim} is not a carrier today, so hiding it drives nothing out of "
        "the residue set and this node proves nothing")
    monkeypatch.setattr(mine, "_carriers",
                        lambda: [p for p in real_carriers() if _rel(p) != victim])

    with pytest.raises(AssertionError) as raised:
        test_the_residue_carriers_are_the_two_pre_convention_writes()
    msg = str(raised.value)
    assert victim in msg, (
        f"the message did not name {victim} as the carrier at fault: {msg}")
    said = msg.lower()
    assert "deleted" in said and "carrier" in said, (
        f"the message did not say the heading was deleted from a carrier: {msg}")
    assert "measured_section_lost" in said, (
        "the message handed over no way to tell which writer removed the heading: "
        f"{msg}")
    assert "date cut" not in said and "_retro_fit" not in said, (
        "a deleted heading was blamed on the date cut again, which is the misdirection "
        f"this change exists to end: {msg}")


def test_a_third_pre_convention_member_is_reported_as_a_moved_date_cut(monkeypatch):
    """The APPEARED direction, same shape: drive a third member into the residue set by
    backdating one real carrier's heading commit, and check the message says the date cut
    moved and borrows no vocabulary from the other direction.

    Backdating is the failure the node's own docstring names ("a heading was committed with
    a backdated date"), and it is reachable without touching the vault: the note is a real
    post-convention carrier and only its committer timestamp is stood up. The last assert
    is the one that matters for #5142 — a message that hedged both ways would send a reader
    to the wrong lookup exactly as the old one did.
    """
    mine = sys.modules[__name__]
    extra = sorted({_rel(p) for p in _carriers()} - RESIDUE_CARRIERS)
    assert extra, (
        "fixture: every carrier is already pre-convention, so nothing can be backdated "
        "into the residue set and this node proves nothing")
    third = extra[0]
    real_write = mine._heading_write
    assert _heading_write(third)[1] >= _convention_ts(), (
        f"fixture: {third}'s heading already predates the convention, so standing its "
        "date up would not add a member and the patch would change nothing")
    monkeypatch.setattr(
        mine, "_heading_write",
        lambda rel: ("backdated", _convention_ts() - 1, "backdated driver commit")
        if rel == third else real_write(rel))

    with pytest.raises(AssertionError) as raised:
        test_the_residue_carriers_are_the_two_pre_convention_writes()
    msg = str(raised.value)
    assert third in msg, f"the message did not name {third} as the member added: {msg}"
    said = msg.lower()
    # Paths come out before the word scan: a note named e.g. `…-lost-…` must not be able
    # to trip the vocabulary check by being quoted.
    for carrier in _carriers():
        said = said.replace(_rel(carrier).lower(), " ")
    assert "gained" in said, (
        f"an added member was not reported as an addition: {msg}")
    assert "date cut" in said and "_retro_fit" in said, (
        f"an added member was not attributed to the date cut moving: {msg}")
    for word in ("deleted", "disappear", "missing", "lost"):
        assert word not in said, (
            f"the added-member message carried the other direction's word {word!r}, "
            f"which is how a reader is sent to the wrong lookup: {msg}")


def test_the_node_s_own_docstring_carries_both_readings_and_both_lookups():
    """What a fresh session reads is the prose on the node, so it is pinned off the live
    object (`__doc__`), not off a line number in this file — a numbered read of a shifted
    file reports a different function, which is the source-shift false red class.

    A red residue node is read by someone who has never seen this vault and cannot tell
    whether the history moved or a heading was deleted, so all four things have to be in
    the docstring: both readings, where each one is looked up, and why the node survives
    the digest worker's own guard.
    """
    raw = test_the_residue_carriers_are_the_two_pre_convention_writes.__doc__ or ""
    flat = " ".join(raw.split())
    said = flat.lower()
    assert "missing" in said and "deleted" in said and "pre-convention carrier" in said, (
        "the docstring no longer says that a vanished member means the heading was "
        f"deleted from a pre-convention carrier: {flat[:300]!r}")
    assert "third member" in said and "date cut" in said, (
        "the docstring no longer carries the third-member reading, so the direction that "
        f"is a provenance problem has no explanation: {flat[:300]!r}")
    assert "measured_section_lost" in said and "meta_json" in said, (
        "the docstring no longer names the queue lookup for the deletion direction")
    assert "absence" in said, (
        "the queue lookup is written as a positive search again: a `measured_section_lost` "
        "row exists only when the digest rewrite did it, so it is the ABSENCE of one that "
        "says another writer deleted the heading")
    assert "vault history" in said, (
        "the docstring no longer says where the removing commit is found")
    assert "workers/sources/youtube_digest.py:773" in flat, (
        "the docstring no longer cites the digest guard, so its claim that the node is "
        "still needed cannot be checked")
    assert "head" in said and "rewrite" in said, (
        "the docstring no longer says why the guard does not cover this: it compares "
        "HEAD's copy only during a digest rewrite")
    # Every number that citation carries is a claim about a file, so each is resolved
    # here: the guard's def, the HEAD read it compares, and its one call site. If one of
    # them stops naming what the prose says, the reading in the docstring is stale and the
    # message says which — that is cheaper than a session trusting a dead pointer.
    guard = Path(__file__).resolve().parents[1] / "workers/sources/youtube_digest.py"
    cited = guard.read_text(encoding="utf-8").splitlines()
    for line_no, wants in ((773, "def _measured_section_lost"),
                           (697, "def _git_head_text"),
                           (1367, "_measured_section_lost")):
        assert wants in cited[line_no - 1], (
            f"the docstring cites {guard.name}:{line_no} for {wants!r}, but that line "
            f"holds {cited[line_no - 1].strip()[:70]!r} — re-point the citation")
    assert sum(1 for ln in cited if "_measured_section_lost" in ln) == 2, (
        "the guard no longer has exactly one call site besides its own def, so the "
        "docstring's claim that a committed deletion elsewhere is outside its reach has "
        "to be re-read")


def test_a_heading_written_by_a_different_item_s_closure_is_refused():
    """The negative control, on real provenance: the origin rule does refuse.

    `knowledge/thinking-effort-per-job-class-2026-10-11.md` is the one carrier whose
    heading postdates `0050139c`; `cd565534` wrote it for the closure of #2576, and its own
    text passes. Give that same real commit provenance a section citing a different item —
    precisely what a sweep over an existing note leaves behind — and the rule names the
    mismatch instead of passing. The note's bytes are only read, never written: the synthetic
    body lives in this call, not in the vault.
    """
    rel = "knowledge/thinking-effort-per-job-class-2026-10-11.md"
    assert _retro_fit(rel, _text(VAULT / rel)) is None, (
        "the one closure-attributed carrier stopped passing, so a refusal below would say "
        "nothing about the mismatch it is meant to catch")
    refused = _retro_fit(rel, f"{HEADING}\n\nCloses #1234, measured 2026-10-11.\n")
    assert refused, (
        "a section whose cited item is not the item whose commit wrote it was accepted, so "
        "the retro-fit pin cannot fail and guards nothing")
    assert ("1234" in refused and "2576" in refused), refused


def test_the_pointer_does_not_pose_as_a_note_that_has_a_section():
    """The skill gains the phrase, never the heading.

    `## Measured in Lloyd` on a line of its own — `INSTANCE` — is what a note that HAS the
    section carries, and a `grep -rl` sweep over `knowledge/` is how they get counted (a
    substring sweep also reports the schema, which defines the heading rather than
    carrying one). The pointer line
    names the rule inside prose, so it cannot be mistaken for an instance of it — which
    is a property of MY OWN line, not of the vault: write `## Measured in Lloyd` into
    the skill and this node is the one that refuses.
    """
    skill = _text(SKILL)
    assert HEADING not in skill, (
        "the skill now carries the section heading itself, so any sweep that counts "
        "`## Measured in Lloyd` finds a 'measured' note where none exists")
    # …and no line of it claims one in prose either. The only reason this file may
    # name the section is to point elsewhere for it, so every mention has to name the
    # file holding the rule. "This skill carries a `Measured in Lloyd` section" passes
    # the heading check above and is still a false claim sitting in the file — which is
    # the half this node is named for and the heading check alone cannot see.
    claiming = [ln for ln in skill.splitlines()
                if "Measured in Lloyd" in ln
                and "knowledge/KNOWLEDGE_SCHEMA.md" not in ln]
    assert claiming == [], (
        "the skill mentions the section without pointing at the file that holds the "
        f"rule, which reads as the skill having one: {claiming}")


# ── #3367: a FIRST-EVER section, which has no heading commit until the land makes one ──
#
# Everything above reads the live vault, where all three carriers already have a heading
# commit behind them (the newest, `cd565534`, predates this file's own `50bba19b`, which
# is why the shape below was never exercised). #3366 was refused by a draw over a proposal
# whose `## Measured in Lloyd` was real, current and unciteable — verbatim at
# `~/.local/state/lloyd-automod/promotions.jsonl`, row `"created_at": "2026-10-26T07:59:25Z"`,
# `"event": "vault_land"`, `"ok": false`, `"item_id": 3366`:
#
#   tests/test_measured_in_lloyd_pointer.py::test_no_file_in_knowledge_gained_the_section_heading:
#   fails against the vault as proposed (every one of 2 draws) and passes against the vault
#   before this land (every one of 2 draws), in the default selection at
#   /home/alansrobotlab/lloyd@89e1904a
#
# The three nodes below re-create exactly that draw: a real git vault, a tracked note with
# NO heading in its history, the section in its working tree. They write only into a temp
# vault, never into this one.

CITED_SECTION = (f"{HEADING}\n\n"
                 "Closes #3366, measured 2026-10-26.\n"
                 "WER over 202 utterances: 11.5 % (baseline 15.3 %).\n")
UNCITED_SECTION = (f"{HEADING}\n\n"
                   "Measured 2026-10-26 over 202 utterances: 11.5 % (baseline 15.3 %).\n")
LAND_MESSAGE = "#3366 add the Lloyd measurement to the jesse-hall live note"


def _first_ever_note(tmp_path, monkeypatch):
    """A git vault holding one tracked note whose history contains no `## Measured in Lloyd`.

    Stands for the digest note #3366 wanted to section: `git log -- <path>` is non-empty, so
    the note is not new, and `git log -S"## Measured in Lloyd" -- <path>` is empty, so no
    commit has ever moved the heading count. `_convention_ts` is pinned to 0 because
    `0050139c` does not exist in a temp vault, and pinning it to 0 states the case: every
    commit here postdates the convention, so nothing is exempt as pre-convention residue and
    a legitimacy verdict can only come from the section's own citation.
    """
    root = tmp_path / "vault"
    (root / "knowledge" / "research").mkdir(parents=True)
    subprocess.run(("git", "init", "-q", "-b", "main", str(root)), check=True,
                   capture_output=True)
    for key, val in (("user.email", "t@e.com"), ("user.name", "t")):
        subprocess.run(("git", "-C", str(root), "config", key, val), check=True,
                       capture_output=True)
    note = root / "knowledge" / "research" / "2026-10-26-note.md"
    note.write_text("# A note the digest worker wrote\n\nNo section yet.\n")
    subprocess.run(("git", "-C", str(root), "add", "-A"), check=True, capture_output=True)
    subprocess.run(("git", "-C", str(root), "commit", "-q", "-m", "note without a section"),
                   check=True, capture_output=True)
    # `sys.modules[__name__]`, not the dotted name: pytest imports a test file by PATH as
    # `test_measured_in_lloyd_pointer`, so importing `tests.test_measured_in_lloyd_pointer`
    # would hand back a second module object and the patch would land on globals this node's
    # own `_heading_write` never reads — which is what a green-looking fixture with a red
    # assert on the live vault looks like.
    mine = sys.modules[__name__]
    monkeypatch.setattr(mine, "VAULT", root)
    monkeypatch.setattr(mine, "_convention_ts", lambda: 0)
    rel = "knowledge/research/2026-10-26-note.md"
    assert not _vault_git("log", "-1", "-S", HEADING, "--format=%h", "--", rel).strip(), (
        "fixture: this note must have no heading in its history, or the case below is a "
        "second-section case and proves nothing about a first one")
    return root, rel


def _commit(root: Path, message: str, paths: list[str]) -> list[str]:
    """Stage exactly `paths`, commit them under `message`, and return that commit's files."""
    for p in paths:
        subprocess.run(("git", "-C", str(root), "add", "--", p), check=True,
                       capture_output=True)
    subprocess.run(("git", "-C", str(root), "commit", "-q", "-m", message), check=True,
                   capture_output=True)
    listed = subprocess.run(("git", "-C", str(root), "show", "--pretty=format:",
                             "--name-only", "HEAD"),
                            capture_output=True, text=True, check=True).stdout
    return sorted(line for line in listed.splitlines() if line.strip())


def test_a_first_ever_section_is_legitimate_once_the_land_commits_its_own_message(tmp_path,
                                                                                  monkeypatch):
    """Clause 2: the section that CANNOT be refused for provenance is the one that can be landed.

    #3367's defect is that `_heading_write` demands the vault commit which introduced the
    heading while the code-agreement probe runs BEFORE the route makes any commit
    (`agreement()` called at `scripts/automod/vault_round.py:2280`, the commit at `:2580`),
    so a first-ever section has no such commit to find and the assert at
    `tests/test_measured_in_lloyd_pointer.py:158` fires — every
    proposed draw red, every pre-land draw green. The three steps below are that sequence,
    in order, and each one is the reason the next is worth asserting.

    1. the section in the working tree with no commit behind it — the refused draw, red;
    2. `VG.commit_proposal`'s mirror commit: the declared paths, the land's own message,
       nothing else in it — which is what the proposed mirror now carries;
    3. `_retro_fit` on the result: legitimate, because the message names #3366 and the
       section cites #3366, so `_retro_fit`'s `written & cited` is non-empty.

    The residue exemption is checked too, because the clause names both nodes and only its
    second one asks about residue: the commit is today's, so it does NOT date under
    `0050139c`, and this section earns its place by citing rather than by being old.
    """
    root, rel = _first_ever_note(tmp_path, monkeypatch)
    (root / rel).write_text(CITED_SECTION)

    with pytest.raises(AssertionError, match="no vault commit ever changed"):
        _heading_write(rel)

    from scripts.automod import vault_guards as VG
    staged = VG.commit_proposal(root, [rel], LAND_MESSAGE)
    assert staged["ok"] is True, staged["reason"]
    assert _commit_files(root) == [rel], (
        "the mirror commit must carry exactly the paths the land declared, or a proposal "
        "would be judged on somebody else's bytes")

    sha, ts, message = _heading_write(rel)
    assert message.strip() == LAND_MESSAGE.strip(), (
        f"the commit the guard reads is not the land's message: {message!r}")
    assert ts >= _convention_ts(), (
        f"a commit made today ({sha}) would be exempted as pre-convention residue, so this "
        "node would be passing on the wrong rule")
    assert _retro_fit(rel, CITED_SECTION) is None, (
        "a first-ever section citing the item the land's message names was still refused, "
        "so the fix did not reach the case #3366 was refused for")


def _commit_files(root: Path) -> list[str]:
    listed = subprocess.run(("git", "-C", str(root), "show", "--pretty=format:",
                             "--name-only", "HEAD"),
                            capture_output=True, text=True, check=True).stdout
    return sorted(line for line in listed.splitlines() if line.strip())


def test_a_first_ever_section_citing_nothing_is_refused_by_its_own_text(tmp_path, monkeypatch):
    """Clause 3: the new path cannot launder a maintenance sweep, because the refusal it
    produces is about the SECTION and not about a missing commit.

    The pre-fix failure mode and the refused-forever failure mode both read as "the node is
    red", so they are distinguished here: this commit EXISTS, `_heading_write` is silent, and
    `_retro_fit` still refuses — which can only be the citation intersection,
    `written & cited`, coming out empty. The message names #3366, exactly as an honest land's
    does; `written = {"3366"}` and `cited = {}` do not intersect, and the text the sweep would
    have to write to pass is a number it does not have: that is what keeps the sweep refused
    now that a first-ever section can be landed.
    """
    root, rel = _first_ever_note(tmp_path, monkeypatch)
    (root / rel).write_text(UNCITED_SECTION)

    from scripts.automod import vault_guards as VG
    assert VG.commit_proposal(root, [rel], LAND_MESSAGE)["ok"] is True
    sha, ts, message = _heading_write(rel)   # the commit exists: nothing missing to blame
    assert sha and message.strip() == LAND_MESSAGE.strip(), (
        f"the guard is not reading the mirror commit: {sha!r} {message!r}")

    refused = _retro_fit(rel, UNCITED_SECTION)
    assert refused, (
        "a `## Measured in Lloyd` citing no item was accepted once a commit carried it, so "
        "the route that let a first-ever section through also let a sweep through")
    assert "3366" in refused and "nothing" in refused, refused


def test_a_first_ever_section_lands_refused_when_the_message_names_no_item(tmp_path,
                                                                          monkeypatch):
    """Clause 3's other half: an EMPTY or item-less land message cannot excuse a section
    either, which is why `message` defaults to "" and why the keyword can be passed without
    a lever.

    `commit_proposal` labels a nameless commit `unlabelled`, and an unlabelled commit names
    no item, so `written` is empty for every proposal in a vault whose land passed no message
    — every section would be refused. That is the safe direction (a probe with no message can
    cost a landing, never grant one), and it is pinned here so a later change cannot make the
    fallback permissive by treating an empty message as a wildcard.
    """
    root, rel = _first_ever_note(tmp_path, monkeypatch)
    (root / rel).write_text(CITED_SECTION)     # cites #3366, as an honest section does

    from scripts.automod import vault_guards as VG
    assert VG.commit_proposal(root, [rel], "nightly: refresh the digest notes")["ok"] is True
    sha, ts, message = _heading_write(rel)
    # The commit carries the land's prose verbatim and names no item in it, which is the
    # state under test. (A land that passed no message at all is labelled `unlabelled` by
    # `commit_proposal`; either way `written` comes out empty.)
    assert sha and message.strip() == "nightly: refresh the digest notes", message

    refused = _retro_fit(rel, CITED_SECTION)
    assert refused, (
        "a commit message naming no backlog item was treated as naming whatever the section "
        "cited, which would let any sweep through by passing no message at all")
    assert "no backlog item" in refused, refused


# ── #5154: a carrier that STOPS carrying the heading, whichever way it left ──
#
# Everything above this line judges a heading that is still there. A heading that was
# deleted is invisible to all of it, for three structural reasons measured at the round's
# base: `_carriers()` yields a path only while the note's text still matches `INSTANCE`, so
# deleting a heading removes the note from the set rather than marking it bad;
# `test_the_measured_section_is_never_retro_fitted` iterates that set, so a gone carrier is
# simply never judged; and `test_the_residue_carriers_are_the_two_pre_convention_writes`
# filters to pre-convention writes, so it does catch a deletion — but only for the two names
# in `RESIDUE_CARRIERS`. Hiding a post-convention carrier out of `_carriers()` left the file
# at its baseline pass count, zero red, while hiding the Tolan carrier failed three nodes.

def test_every_carrier_vault_history_names_still_carries_the_heading():
    """Every note history credits with the section still carries it — including the notes
    written after the convention, which no node here could see losing it.

    This is the alarm #5142's owed entry recorded and #5124 left open: a heading deleted
    from a post-convention carrier shrank `_carriers()` silently, and the one node that
    reads deletions was scoped by construction to the pre-convention pair.

    The expected set is one `git log -S` pickaxe read over `knowledge/` (`_expected_carriers`),
    not a count and not a roster, because both of those made the earlier version of this pin
    red at an ordinary closure. A note history names that is still a carrier costs nothing
    here, and a carrier history has never named is #3367's first-ever section mid-land —
    those notes judge it, so the comparison runs one way only.

    The digest worker's own guard is not a substitute: `_measured_section_lost` compares
    HEAD's copy only while rewriting a digest note, and that branch records a
    `measured_section_lost` run row rather than restoring anything or reddening a test, so a
    heading deleted and committed by any other writer — or in a note that is not a digest
    note at all — reaches no test but this one.

    Two ways to leave, two messages, because the reader's next move differs: a note still on
    disk that no longer carries the heading lost it to a deletion and needs the removing
    commit, while a path history names that is gone from disk is a deleted or renamed note,
    where the heading went with the file and the question is which of those happened. The
    drivers below each check that its own message names the right lookup and steals none of
    the other's words.
    """
    offenders = _lost_carriers(_expected_carriers(), {_rel(p) for p in _carriers()})
    assert offenders == [], "\n".join(offenders)


def test_a_post_convention_carrier_hidden_from_the_set_is_reported_as_a_deletion(monkeypatch):
    """Clause 1 and 4 of #5154, driven on the live vault: take a POST-convention carrier out
    of `_carriers()` and read what the pin above actually raises.

    Hiding is the only stand-in a deleted heading has here, because `_carriers()` rglobs the
    live vault and removing a heading for real would be editing somebody's note. The victim
    is derived, not named — the first carrier whose heading commit postdates the convention
    — and the fixture insists it is a live carrier before patching, so a note that had
    already lost its heading or been renamed makes this node fail as a broken fixture rather
    than pass as a green no-op.
    """
    mine = sys.modules[__name__]
    live = {_rel(p) for p in mine._carriers()}
    post_convention = sorted(rel for rel in _expected_carriers()
                             if _heading_write(rel)[1] >= _convention_ts())
    assert post_convention, (
        "fixture: vault history names no carrier whose heading postdates the convention, so "
        "no note could be hidden and the pin below would have no driver")
    victim = post_convention[0]
    assert victim in live, (
        f"fixture: {victim} is named by vault history but is not a live carrier today, so "
        "hiding it takes nothing out of `_carriers()` and this node proves nothing")
    real_carriers = mine._carriers
    monkeypatch.setattr(mine, "_carriers",
                        lambda: [p for p in real_carriers() if _rel(p) != victim])

    with pytest.raises(AssertionError) as raised:
        test_every_carrier_vault_history_names_still_carries_the_heading()
    msg = str(raised.value)
    assert victim in msg, f"the message did not name {victim} as the carrier at fault: {msg}"
    said = msg.lower()
    # Paths come out before the word scan, as in the residue drivers: a note named e.g.
    # `…-renamed-…` must not be able to trip the vocabulary check by being quoted.
    for path in [victim, *live]:
        said = said.replace(path.lower(), " ")
    assert "deleted" in said and "carrier" in said, (
        f"the message did not say the heading was deleted from a carrier: {msg}")
    assert "measured_section_lost" in said, (
        "the message handed over no way to tell which writer removed the heading: "
        f"{msg}")
    assert "renamed" not in said and "not on disk" not in said, (
        "a note that is still on disk was sent to the deleted-or-renamed lookup, which is "
        f"how a reader ends up hunting for a file that is in front of them: {msg}")


def _note_that_had_a_section(tmp_path, monkeypatch):
    """A git vault holding one note whose history DOES carry the section, committed for real.

    Built on `_first_ever_note`, so `VAULT` and `_convention_ts` are already pointed at the
    temp tree, and nothing here is monkeypatched at the reader: the heading really is
    committed and it really stops being a carrier afterwards, which is what makes the two
    nodes below evidence rather than a picture of evidence.
    """
    root, rel = _first_ever_note(tmp_path, monkeypatch)
    (root / rel).write_text(CITED_SECTION)
    _commit(root, LAND_MESSAGE, [rel])
    assert rel in _expected_carriers(), (
        f"fixture: {rel} carries the section but vault history does not name it, so the pin "
        "would be judging nothing")
    return root, rel


def test_a_heading_dropped_from_a_note_that_stays_is_reported_as_a_deletion(tmp_path,
                                                                           monkeypatch):
    """The real thing, not a stand-in: commit a section, then commit its removal, and the pin
    reddens on the live reader with no patch anywhere.

    The node above hides a carrier out of a function; this one deletes a heading from a file
    that stays on disk, which is exactly the incident #5154 is about. `_carriers()` finding
    nothing is asserted rather than assumed, so the red below cannot come from the fixture
    having failed to write the section in the first place.
    """
    root, rel = _note_that_had_a_section(tmp_path, monkeypatch)
    (root / rel).write_text("# A note the digest worker wrote\n\nNo section yet.\n")
    _commit(root, "nightly: tidy the note", [rel])
    assert _carriers() == [], (
        f"fixture: {rel} still carries the heading, so nothing was deleted to report")

    with pytest.raises(AssertionError) as raised:
        test_every_carrier_vault_history_names_still_carries_the_heading()
    msg = str(raised.value)
    assert rel in msg, f"the message did not name {rel} as the carrier at fault: {msg}"
    said = msg.lower().replace(rel.lower(), " ")
    assert "deleted" in said and "carrier" in said, (
        f"a heading removed from a note still on disk was not reported as a deletion: {msg}")
    assert "renamed" not in said and "not on disk" not in said, (
        f"a note that is still on disk was reported as a missing file: {msg}")


def test_a_new_closure_adding_a_carrier_needs_no_edit_here(tmp_path, monkeypatch):
    """The pin grows by itself when a closure adds a carrier, which is the only way a set
    derived from history can answer clause 2.

    This is also the seam that broke once: the vault-land code-agreement probe runs these
    nodes against a mirror of the vault with the proposal committed into it
    (`commit_proposal`, `scripts/automod/vault_guards.py`), and #3366 was refused because a
    guard read history that did not yet contain the section it was judging. A pin holding the
    current carrier set — as a name list or a count — would refuse that land again, so the
    step is replayed here with the route's own call: the note gains the section, the land's
    message commits it, and the expected set has to gain the member and then find nothing
    wrong. The assertion that the pickaxe read really did gain it is the one that matters:
    without it a set that simply never contains new notes would pass this node forever.
    """
    root, rel = _first_ever_note(tmp_path, monkeypatch)
    (root / rel).write_text(CITED_SECTION)

    from scripts.automod import vault_guards as VG
    assert VG.commit_proposal(root, [rel], LAND_MESSAGE)["ok"] is True
    assert rel in _expected_carriers(), (
        "the pickaxe read did not gain the note the land has just committed, so the expected "
        "set is not history-derived and a fifth carrier would need an edit here")
    test_every_carrier_vault_history_names_still_carries_the_heading()


def test_a_history_named_note_that_is_gone_is_reported_as_deleted_or_renamed(tmp_path,
                                                                            monkeypatch):
    """Clause 5: the other exit, driven for real — delete the note, commit the deletion, and
    the message says the file is gone instead of blaming a heading dropped from a live carrier.

    A reader told "the heading was deleted from a carrier" about a note that no longer exists
    goes looking for a writer that never touched a live note, so this message has to name the
    path, say the file is not on disk and offer the rename lookup — and must not use the word
    the other message turns on.
    """
    root, rel = _note_that_had_a_section(tmp_path, monkeypatch)
    (root / rel).unlink()
    _commit(root, "retire the note and its measurement", [rel])
    assert not (root / rel).exists(), "fixture: the deletion must be real"
    assert _expected_carriers() == {rel}, (
        "fixture: vault history must still name the deleted path, or there is no "
        "history-named-but-absent case to drive")

    with pytest.raises(AssertionError) as raised:
        test_every_carrier_vault_history_names_still_carries_the_heading()
    msg = str(raised.value)
    assert rel in msg, f"the message did not name {rel} as the missing note: {msg}"
    said = msg.lower().replace(rel.lower(), " ")
    assert "not on disk" in said and "renamed" in said, (
        "a note that is gone from disk was not reported as a deleted or renamed note: "
        f"{msg}")
    assert "carrier" not in said, (
        "the missing-file message used the deleted-heading message's word, so a reader "
        f"cannot tell the two cases apart: {msg}")
