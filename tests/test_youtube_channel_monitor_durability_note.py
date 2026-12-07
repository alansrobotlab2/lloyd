"""The Vault durability block must blame only a route that can reach `~/obsidian`.

#4015 wrote the commit-at-write route, and above it a comment recording why the
route exists: enrichment notes that were written to the vault and then deleted
before the nightly sweep ever committed them. That comment carried an attribution
that was false from the day it was written — it named the guardian's
`git stash push -u` and `git clean -fd -- <paths>` as a deleter of VAULT files, at
lines 209 and 221 of `agent-services/guardian/rollback.py` — and the guardian cannot
do that.
Its only two production callers pass `self.repo`, whose `--repo` default is
`policy.REPO` = `/home/alansrobotlab/lloyd`: the CODE tree. The clean is further
scoped to `CLEAN_PATHS`, and the copy-aside is `.py`-only. Nothing in that path
touches `~/obsidian`, so a reader chasing a lost note followed the comment into a
subsystem that was never involved. The cited line numbers had also drifted twice
(the stash is not at :209 and the clean is not at :221), which is why the
replacement names functions and constants instead of numbers.

The same sentences had a second carrier — a comment block in
`tests/test_youtube_channel_monitor.py` — and a softer one in an assertion message
there, so correcting only the module would have left the false lead in print.

Nothing read these two files' text before this file existed (`git grep -n
'youtube_channel_monitor' -- tests/` outside its own test file returns only
behaviour and shape tests), which is exactly how the wrong attribution survived the
four weeks between `6a2e2971b` (2026-11-09, the commit that wrote the block for #4015)
and this round. These nodes read the source as written, the way
`tests/test_automod_doc_claims.py` reads `architecture/automod.md`: the claim is
about what a later reader finds in a comment, so the artifact under test IS the
prose. Numbers in the asserts below are quoted from the shipped text; re-check
them against the files, not against this docstring.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MONITOR = ROOT / "scripts" / "youtube_channel_monitor.py"
MONITOR_TEST = ROOT / "tests" / "test_youtube_channel_monitor.py"
PROBE = ROOT / "app" / "research_untracked_probe.py"

BLOCK_START = "# ── Vault durability (#4015) "
BLOCK_END = "VAULT_COMMIT_SCRIPT = os.path.join"


def _monitor_text() -> str:
    return MONITOR.read_text(encoding="utf-8")


def _durability_block() -> str:
    """The `# ── Vault durability (#4015)` comment, up to the constant it introduces.

    Scoped rather than whole-file so the presence asserts mean "this block says it",
    not "the string appears somewhere in 2,900 lines".
    """
    text = _monitor_text()
    start = text.index(BLOCK_START)
    end = text.index(BLOCK_END, start)
    return text[start:end]


def _guardian_rollback_cites(path: Path) -> list[str]:
    """Every `rollback.py:<digits>` citation in one file, verbatim."""
    return re.findall(r"rollback\.py:[0-9]+", path.read_text(encoding="utf-8"))


# ── clause 1: no guardian attribution survives in the monitor ─────────────────────


def test_the_monitor_module_cites_no_guardian_rollback_route():
    """Clause 1: the false lead is gone from `scripts/youtube_channel_monitor.py`.

    Mirrors `git grep -nE 'rollback[.]py|stash push|clean -fd' --
    scripts/youtube_channel_monitor.py` returning no match, over the whole file and
    not just the block: a stale attribution that moved house inside the same module
    would still send a reader to the guardian. `restore_tree` and `preserve_evidence`
    are the guardian's two functions; naming them WITHOUT the stash/clean verbs is
    allowed, and wanted — the ruled-out paragraph below has to say which machinery it
    is ruling out — so the ban is on the module path and the two destructive verbs,
    the way the clause states it.
    """
    text = _monitor_text()
    for forbidden in ("rollback.py", "stash push", "clean -fd"):
        assert forbidden not in text, (
            f"the monitor is citing the guardian again ({forbidden!r}); the durability "
            f"block must attribute vault deletions only to routes that reach ~/obsidian")


def test_the_durability_block_is_still_there_and_still_explains_the_loss():
    """The rewrite must not have quietly deleted the reason the block exists.

    #4939's change is an attribution fix. The six lost notes, their bundles, the
    empty `git log --all`, and the untracked-window mechanism are the load-bearing
    facts #4015 recorded, and a rewrite that dropped them while fixing a clause would
    be a worse comment than the wrong one.
    """
    block = _durability_block()
    assert "Vault durability (#4015)" in block
    for note in ("siyan-zhao-OPSD", "thunlp-OPD", "StellarCurtain-OPDArena",
                 "runpod-flash", "runpod-flash-examples", "modular-modular"):
        assert note in block, f"a lost note dropped out of the record: {note}"
    for bundle in ("oAtwkQg4ijI", "XczFLWEntiE", "7BcQdtRA3Tc"):
        assert bundle in block, f"a bundle id dropped out of the record: {bundle}"
    assert "git log --all" in block, "the un-recoverability proof is the point of the list"
    assert "unattributed dirty state" in block, \
        "the nightly sweep whose window is the exposure has to stay named"


# ── clause 2: one live route, named ───────────────────────────────────────────────


def test_the_block_names_bidirectional_sync_as_the_only_live_route():
    """Clause 2: sync is named as the single surviving route, and the count says one.

    `ob sync` is bidirectional per its own gate comment
    (`agent-services/bin/start-obsidian-sync.sh`: "`ob sync` is bidirectional and
    pushes local deletions as remote ones") and runs under
    `agent-services/supervisor/conf.d/agent-obsidian-sync.conf`, so a remote-side
    deletion arrives here with no git trace. Assert BOTH names: the command a reader
    would run, and the program a reader would look for in `supervisorctl`.
    """
    block = _durability_block()
    assert "`ob sync`" in block, "the live route has to be named by its command: " + block
    assert "agent-obsidian-sync" in block, \
        "and by the supervised program that runs it, which is what an operator greps"
    assert "bidirectional" in block, "the property that makes it capable of this"
    assert "one live route" in block, "the count is one, not three"
    assert "three live routes" not in block, "the old count must not survive anywhere"
    assert "three live routes" not in _monitor_text()


# ── clause 3: the two ruled-out routes, each with its reason ─────────────────────


def test_the_block_rules_out_the_guardian_pair_with_its_reason():
    """Clause 3a: the guardian is ruled out BY THE REASON, not by deletion.

    Ruling it out silently would leave the next reader to re-derive it, and the
    derivation is the whole finding: the pair acts on `policy.REPO`, the code tree,
    and its clean is scoped to `CLEAN_PATHS`. `policy.py` states REPO as
    `/home/alansrobotlab/lloyd` and CLEAN_PATHS as the six source directories, so
    neither call can reach a vault path.
    """
    block = _durability_block()
    assert "preserve_evidence" in block and "restore_tree" in block, \
        "the guardian's two functions must still be identifiable by name"
    assert "ruled out" in block, "and identifiable as ruled out, not as a suspect"
    assert "policy.REPO" in block, "with the reason: the tree the guardian acts on"
    assert "code tree" in block, "stated in words a reader does not have to resolve"
    assert "CLEAN_PATHS" in block, "and the scope of the clean half"


def test_the_block_rules_out_the_refused_vault_land_with_its_reason():
    """Clause 3b: the refused-land revert is ruled out by its arming, per #3375.

    `0ed02062e` ("A refused vault land keeps an untracked backlog item file instead
    of deleting it"), widened by #3375, means a refused `automod_vault_land` reverts
    only what its arming covers — `ARMING_PATH_PREFIXES = ("autonomy/", "skills/")`
    — and leaves every other untracked path on disk. The old comment cited this route
    as a live deleter of `knowledge/` notes, which stopped being true at that commit;
    the six losses all predate it. Naming `ARMING_PATH_PREFIXES` and #3375 is what
    keeps a later reader from re-opening the same dead lead.
    """
    block = _durability_block()
    assert "automod_vault_land" in block, "the refused-land route stays named"
    assert "ARMING_PATH_PREFIXES" in block, \
        "and is ruled out by the constant that scopes it, not by a line number"
    assert "#3375" in block, "with the item that settled the scoping"
    assert "knowledge/" in block, \
        "and the word that says why the six cannot be blamed on it now"


# ── clause 4: no rollback.py line cite left in any .py ────────────────────────────


def test_no_python_file_cites_a_guardian_rollback_line_number():
    """Clause 4: the shipped check is a repo-wide zero, and this node IS that check.

    Mirrors `git grep -nE 'rollback[.]py:[0-9]' -- '*.py'` over the tracked files, with
    no exclusion — and this file is one of them, so its own prose cannot spell the
    banned shape to illustrate it. That is not a hypothetical: the first version of
    this node quoted the original wrong cite — line 209 of that module, whose real
    stash call sits elsewhere — in a docstring, and the node failed on its own file:
    it passed locally only because that file was still untracked at the time. Every
    number quoted below is therefore prose, never `module:number`. Two matches sat
    outside this item's subject and had to be handled to get there:
    `tests/test_guardian_rollback.py` cited its OWN line 581 — for
    `_fake_guardian`'s docstring — twice, and `test_guardian_rollback.py` ends in
    `rollback.py`, so the item's pattern matched a file that is not
    `agent-services/guardian/rollback.py` at all. Those two comments now read "line 581
    of this file", which is the same precision inside one file and keeps line 581
    pointing at the text it means (both edits are one line for one line, below 581, and
    the file is still 2,354 lines). The second of them also said the citing comment was
    "further down" when the only one was at 1610, above it; it now says "up".
    """
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.py"],
                             capture_output=True, text=True, check=True).stdout.split()
    offenders = {}
    for rel in tracked:
        hits = _guardian_rollback_cites(ROOT / rel)
        if hits:
            offenders[rel] = hits
    assert not offenders, (
        "some tracked .py cites a rollback module by line number again — the drift "
        f"class this item exists to end: {offenders}")


def test_the_two_carriers_the_item_named_now_name_functions_instead():
    """Clause 4's named half, asserted positively.

    `tests/test_youtube_channel_monitor.py:843-845` repeated the guardian attribution
    verbatim, and its softer sibling at ~:1013 said `git clean -fd` and `git stash
    push -u` delete an untracked file; both are gone, and
    `app/research_untracked_probe.py` — the one place a guardian mention is
    legitimate, because that docstring is where the exclusion is RECORDED — now names
    `preserve_evidence` / `restore_tree` and no `rollback.py` path at all.
    """
    test_text = MONITOR_TEST.read_text(encoding="utf-8")
    assert not _guardian_rollback_cites(MONITOR_TEST), \
        "the test file is back to citing guardian rollback lines"
    assert "stash push" not in test_text and "clean -fd" not in test_text, \
        "the duplicate attribution survived"

    assert not _guardian_rollback_cites(PROBE), "the probe cites rollback by number"
    probe_text = PROBE.read_text(encoding="utf-8")
    assert "rollback.py" not in probe_text, \
        "the probe names the module path again; this round's check is repo-wide zero"
    assert "preserve_evidence" in probe_text and "restore_tree" in probe_text, \
        "and must name the pair by function instead"
    assert "policy.REPO" in probe_text, "keeping the reason it rules them out"


def test_no_comment_hands_out_the_loss_store_as_a_place_to_look():
    """No prose may point at a file that has never been written.

    `~/lloyd-data/research-untracked-probe/` holds `samples.jsonl` and nothing else
    (232,589 bytes, newest sample `2026-12-07T00:30:17+00:00`, measured 2026-12-06 with
    `ls -l` and `tail -1`), so `losses.jsonl` has never been written: the probe opens
    that name only in `_append(directory / LOSSES_FILENAME, *losses)`, reached on the
    first bracketed loss, and #4865's owed check found every path it ever saw untracked
    still on disk.
    A comment spelling the path out is therefore a dead lead — the same class of defect
    as the guardian attribution — so the ban is on writing the path down at all: the
    filename is a constant and the directory is resolver-derived, and a reader who
    needs the store gets it from the instrument, `app/research_untracked_probe.py`.
    """
    for path in (MONITOR, MONITOR_TEST, PROBE):
        text = path.read_text(encoding="utf-8")
        dead = re.findall(r"(?:research-untracked-probe[/\w]*losses|lloyd-data[^\n]{0,40}losses)",
                          text)
        assert not dead, (
            f"{path.name} spells out a loss-store path that does not exist on disk yet: "
            f"{dead} — name the instrument instead")
    assert "losses.jsonl" not in _durability_block(), \
        "the durability block sends its reader to a store, not to the instrument"


def test_the_durability_block_cites_functions_not_line_numbers():
    """The shape that cannot drift: no `:NNN` citation anywhere in the block.

    The original comment cited that module by two line numbers, 209 and 221; both had
    already moved (the stash is elsewhere, the clean is elsewhere) and the numbers were
    wrong in both directions relative to the commit that wrote them. A function name
    survives a 34-line drift; a bare number does not, and nothing guards
    script-comment cites —
    #4806's bare-line-cite refusal grades served `skills/*/SKILL.md` only, by ruling.
    """
    block = _durability_block()
    cited = re.findall(r"[\w/.-]+[.]py:[0-9]+", block)
    assert not cited, f"the block cites source lines by number again: {cited}"
