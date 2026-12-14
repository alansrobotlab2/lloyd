"""#2317: a task description that quotes a constant's OLD value is caught.

`autonomy/79-retention-sweep.md` states its script's windows as numbers hand-copied
out of `scripts/groundskeeper/retention-sweep.py`. `01dea8bc` moved
`LEDGER_ARCHIVE_AGE_DAYS` from 30 to 14 and the description went on saying the old
number for three weeks, which was the third repair of that one file's prose (#1573,
#1734, #2098) with no guard after any of them. These nodes pin the guard's resolver.

Two rules these nodes hold themselves to, both from how this kind of check has failed
here before:

* **The red→green pair lives in the default selection.** #2036's lesson, written into
  `scripts/automod/vault_guards.py`: `agreement()` is a pytest-delta probe, so it
  refuses a land only when some node already reads BOTH sides — and for this drift no
  node read the description's numbers at all, which is precisely why the stale prose
  landed unchallenged. `test_the_gate_selection_collects_both_halves_of_the_pair`
  below is the node that keeps that true, because #1276's lesson is the other half:
  a red test that lives outside the gate's `-m "not live_vault"` selection enforces
  nothing.
* **No node pins a number the tree owns.** `01dea8bc` is also a constant-MIRROR trap:
  a test that hard-codes `LEDGER_ARCHIVE_AGE_DAYS = 14` goes red the day someone
  legitimately moves it (#1050, and the mirror detector in `scripts/automod/review.py`
  exists to catch exactly that). So every expected number below comes from
  `FIXTURE_TREE` — a tree this file invents, in the shape `tree_constants()` returns —
  and the one node that reads the real tree asserts the pair count is non-zero, never
  a value.
"""
from __future__ import annotations

import importlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.automod import constant_quotes as CQ

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "constant_quotes"
# The checkout these tests are RUNNING in (#1750), not a main checkout: a round that
# moves `LEDGER_ARCHIVE_AGE_DAYS` must see its own round, and `tree_constants()` of
# the live `~/lloyd` would answer about the tree before the round instead.
REPO = str(HERE.parent)

#: A tree of this file's own making, in the shape `tree_constants()` returns: name to
#: value. It is a module dict rather than a JSON file on purpose — `*.json` is ignored
#: repo-wide (`.gitignore`'s blanket rule, with per-directory negations as the only
#: exception), so a committed `tree.json` here would exist only in the worktree that
#: wrote it, and every node that read it would ERROR in the gate's clean checkout while
#: the suite stayed green. #2317's first gate learned that the hard way.
#:
#: The VALUES are this file's, not the tree's: no node here asserts what
#: `LEDGER_ARCHIVE_AGE_DAYS` equals in `retention-sweep.py`, because that number is
#: somebody else's to move (#1050). They are chosen to keep the three stores the real
#: file contrasts distinguishable from each other (90, 30, 14, 7), so an inverted
#: binding shows up as a wrong value rather than as a coincidence.
#:
#: `TICK_BUDGET_S` is the float half of #5213: a name in the same invented shape whose
#: value carries a decimal, which is the spelling the real tree has
#: (`PROBE_BUDGET_CEILING_S = 1200.0` in `scripts/automod/vault_guards.py`) and the
#: scrape could not read before this round. Its name is this file's, and no node here
#: asserts what any real constant equals.
FIXTURE_TREE = {
    "LEDGER_ARCHIVE_AGE_DAYS": 14,
    "WORKTREE_DIR_MAX_AGE_DAYS": 7,
    "BRANCH_MAX_AGE_DAYS": 30,
    "VOICE_TURNS_MAX_AGE_DAYS": 90,
    "BACKGROUND_SESSION_ARCHIVE_AGE_DAYS": 30,
    "SESSION_ARCHIVE_AGE_DAYS": 90,
    "TICK_BUDGET_S": 1200.0,
}


@pytest.fixture
def fixture_tree() -> dict[str, int]:
    """A copy, so a node that mutates the tree cannot reach its neighbours."""
    return dict(FIXTURE_TREE)


@pytest.fixture
def task_description() -> str:
    """The front-matter description of the fixture task file, read the way the
    landing route reads it — body and Activity Log excluded.
    """
    return CQ.front_matter_description((FIXTURES / "retention-task.md").read_text())


def test_the_corrected_fixture_yields_no_mismatch(task_description, fixture_tree):
    """Green half of the pair: every number in the fixture matches the fixture tree.

    The count is asserted alongside the emptiness, because `0 mismatches` is what a
    resolver that read nothing also prints — see
    `test_a_description_naming_no_tree_constant_is_instrument_failure`.
    """
    out = CQ.mismatches(task_description, fixture_tree)
    assert list(out) == []
    assert out.resolved == 4


def test_one_wrong_number_yields_exactly_one_tuple(task_description, fixture_tree):
    """Red half of the pair: the ledger window says 90 where the fixture tree says 14.

    Exactly ONE tuple, not two: the same description quotes three other constants
    correctly and names a fourth number (`the 30 the file stores use`) that is prose
    argument, not a quote — a resolver that reported either of those would make the
    refusal it writes worthless.
    """
    stale = task_description.replace("LEDGER_ARCHIVE_AGE_DAYS (14)",
                                     "LEDGER_ARCHIVE_AGE_DAYS (90)")
    assert stale != task_description, "fixture no longer states the pair this edits"
    out = CQ.mismatches(stale, fixture_tree)
    assert list(out) == [("LEDGER_ARCHIVE_AGE_DAYS", 90,
                          fixture_tree["LEDGER_ARCHIVE_AGE_DAYS"])]
    assert out.resolved == 4, "the three correct quotes are still resolved pairs"


def test_all_three_spellings_in_the_real_file_shape_resolve(task_description,
                                                            fixture_tree):
    """The clause's grammar, spelled out. #79's description states its windows three
    ways, and a resolver that read only one of them would wave through a stale move on
    most of the file it exists to protect: `NAME (N)` alone reaches 3 of the 9 pairs
    that file states (`WORKTREE_DIR_MAX_AGE_DAYS`, `BRANCH_MAX_AGE_DAYS`,
    `LEDGER_ARCHIVE_AGE_DAYS`), and across the whole corpus it is 3 of the 8 pairs the
    resolver resolves today — measured by disabling each layer of this grammar in
    turn, not guessed.
    """
    assert CQ.mismatches(task_description, fixture_tree).names == (
        # NAME (N)
        "LEDGER_ARCHIVE_AGE_DAYS", "WORKTREE_DIR_MAX_AGE_DAYS",
        # NAME (N, prose argument that contains a second number)
        "VOICE_TURNS_MAX_AGE_DAYS",
        # Nd ... (NAME — the number comes first and the name is inside brackets
        "BACKGROUND_SESSION_ARCHIVE_AGE_DAYS")


def test_only_the_first_number_in_a_prose_parenthesis_is_the_value(fixture_tree):
    """`VOICE_TURNS_MAX_AGE_DAYS (90, deliberately not the 30 the file stores use…)`.

    The second number is the argument FOR 90, and the tree's value is 90, so a
    resolver that took the last number in the brackets would report this correct
    description as a mismatch — a false refusal on the file that motivated the guard.
    """
    text = ("VOICE_TURNS_MAX_AGE_DAYS (90, deliberately not the 30 the file stores "
            "use, because a voice turn is small)")
    assert list(CQ.mismatches(text, fixture_tree)) == []


def test_a_day_count_before_the_name_binds_to_it(fixture_tree):
    """`deleted >30d on mtime (BACKGROUND_SESSION_ARCHIVE_AGE_DAYS)` — the number is
    written first and the name is named inside the following brackets, the spelling
    #79 uses for four of its stores. The value here is 30, matching the fixture tree,
    so the pair must RESOLVE (count it) and not mismatch.
    """
    text = "sessions deleted >30d on mtime (BACKGROUND_SESSION_ARCHIVE_AGE_DAYS)"
    out = CQ.mismatches(text, fixture_tree)
    assert list(out) == []
    assert out.resolved == 1


def test_a_number_that_is_not_the_trees_in_that_third_spelling_is_caught(fixture_tree):
    """The same spelling, wrong: a moved constant stated as `>90d` is one mismatch.

    This is the case that would be missed entirely by a `NAME (N)`-only grammar, and
    it is the shape `PROVENANCE_ARCHIVE_AGE_DAYS`, `SPILL_MAX_AGE_DAYS` and
    `GROUNDSKEEPER_QUEUE_MAX_AGE_DAYS` take in the real file — all 30 in the tree
    today, so nothing is wrong now, and nothing would ever be caught either.
    """
    text = "sessions deleted >90d on mtime (BACKGROUND_SESSION_ARCHIVE_AGE_DAYS)"
    out = CQ.mismatches(text, fixture_tree)
    assert list(out) == [("BACKGROUND_SESSION_ARCHIVE_AGE_DAYS", 90,
                          fixture_tree["BACKGROUND_SESSION_ARCHIVE_AGE_DAYS"])]


def test_a_git_tree_is_scraped_from_tracked_files_only(tmp_path):
    """The branch the GATE actually takes, pinned: `tree_constants` of a checkout.

    Every other node here points `tree_constants` at a `tmp_path`, which has no `.git`
    and so walks the directory — while both real callers (`vault_round.validate` via
    `LLOYD_HOME`, and the review rung via the round's worktree) hand it a git tree,
    where the scrape is `git grep` and sees tracked files only. A round that moves a
    constant has committed it, so the two branches agree in practice; this node is what
    makes that an observation rather than an assumption, and it pins the one difference
    between them: a constant sitting in an UNtracked file is invisible to the guard,
    which is how a `.py` written but never committed answers as if it did not exist.
    """
    git = subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)],
                         capture_output=True, text=True)
    assert git.returncode == 0, git.stderr
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@e.com"],
                   capture_output=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"],
                   capture_output=True)
    (tmp_path / "tracked.py").write_text("TRACKED_WINDOW = 21\n")
    (tmp_path / "untracked.py").write_text("UNTRACKED_WINDOW = 22\n")
    committed = subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.py"],
                               capture_output=True, text=True)
    assert committed.returncode == 0, committed.stderr
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "base"],
                   capture_output=True)
    out = CQ.tree_constants(tmp_path)
    assert out.get("TRACKED_WINDOW") == 21, out
    assert "UNTRACKED_WINDOW" not in out, out


def test_a_number_too_far_back_or_behind_a_break_binds_nothing(fixture_tree):
    """Both ways a stray `Nd` could be attributed to the wrong constant, refused.

    80 characters is the real requirement (the live file's longest name-before-number
    span is `30d for a background session (platform autonomy or worker, BACKGROUND_…`
    = 56 characters) and a `)` or `;` between number and name means the number
    belongs to a group that already closed — a store list reads `30d (A); 45d (B)`
    and B must not inherit A's window.
    """
    near = ("deleted >30d on mtime (BACKGROUND_SESSION_ARCHIVE_AGE_DAYS) when idle")
    assert CQ.mismatches(near, fixture_tree).resolved == 1, (
        "the same number, right beside the name, must bind — this node's other half")
    far = ("deleted >30d, and every other store the sweep touches is listed here in "
           "prose before we get to the constant itself "
           "(BACKGROUND_SESSION_ARCHIVE_AGE_DAYS)")
    assert CQ.mismatches(far, fixture_tree).resolved == 0, (
        "one word changed from `near` and the number is 106 characters away: the "
        "window is what separates them, so both halves have to be asserted")
    stored = ("ledger rows past 14d (LEDGER_ARCHIVE_AGE_DAYS); sessions past 90d "
              "(BACKGROUND_SESSION_ARCHIVE_AGE_DAYS)")
    out = CQ.mismatches(stored, fixture_tree)
    assert list(out) == [("BACKGROUND_SESSION_ARCHIVE_AGE_DAYS", 90,
                          fixture_tree["BACKGROUND_SESSION_ARCHIVE_AGE_DAYS"])], (
        "the second store bound the FIRST store's 14 instead of its own 90")
    assert out.resolved == 2, "both pairs resolved; only the second one disagrees"


def test_a_name_written_without_a_number_beside_it_resolves_no_pair(fixture_tree):
    """`older than PROVENANCE_ARCHIVE_AGE_DAYS days` states no value, so nothing here
    can disagree — and the denominator says which case the caller is in, which is the
    difference between this module and a check that silently reads nothing.
    """
    text = "provenance jsonl older than PROVENANCE_ARCHIVE_AGE_DAYS days are removed"
    out = CQ.mismatches(text, fixture_tree)
    assert list(out) == []
    assert out.resolved == 0


def test_a_description_naming_no_tree_constant_is_instrument_failure(fixture_tree):
    """Clause 2: zero resolved pairs is distinguishable from agreement.

    A description that quotes nothing and a description that quotes everything
    correctly both produce zero mismatches; #1691's zero-denominator rule is that
    reading the first as the second is the bug, not an edge case.
    """
    empty = CQ.mismatches("sweep the stores daily and report the counts", fixture_tree)
    assert list(empty) == []
    assert empty.resolved == 0
    assert empty.instrument_failed is True
    assert "0 description/constant pairs resolved" in empty.summary()
    correct = CQ.mismatches(task_description_of(fixture_tree), fixture_tree)
    assert correct.instrument_failed is False
    assert "instrument failure" not in correct.summary()


def task_description_of(fixture_tree) -> str:
    """The corrected fixture description, for the assertion that a REAL check
    reports itself as having run."""
    return CQ.front_matter_description((FIXTURES / "retention-task.md").read_text())


def test_an_empty_description_is_instrument_failure(fixture_tree):
    assert CQ.mismatches("", fixture_tree).instrument_failed is True
    assert CQ.mismatches("LEDGER_ARCHIVE_AGE_DAYS (14)", {}).instrument_failed is True


def test_the_scan_reports_one_denominator_for_the_whole_corpus(fixture_tree):
    """Corpus-level denominator: 2 files × 4 pairs, with the silent file listed.

    `pairs` is what a caller must read before believing `mismatched == []`. The
    `silent` list is the same fact one file down, and is NOT an error: most autonomy
    tasks legitimately name no constant, and a land that touches one of them must not
    be refused for it — which is why the rail returns no error for a silent file and
    the witness node is what reads the total.
    """
    good = task_description_of(fixture_tree)
    stale = good.replace("WORKTREE_DIR_MAX_AGE_DAYS (7)",
                         "WORKTREE_DIR_MAX_AGE_DAYS (30)")
    out = CQ.scan({"autonomy/79-retention-sweep.md": stale,
                   "autonomy/quiet-task.md": "do the thing every morning",
                   "autonomy/also-clean.md": good}, fixture_tree)
    assert out["mismatched"] == [("autonomy/79-retention-sweep.md",
                                  "WORKTREE_DIR_MAX_AGE_DAYS", 30,
                                  fixture_tree["WORKTREE_DIR_MAX_AGE_DAYS"])]
    assert out["pairs"] == 8, "4 pairs from each of the two files that name one"
    assert out["silent"] == ["autonomy/quiet-task.md"]
    assert "8 resolved pair(s)" in out["report"]


def test_a_corpus_that_resolves_nothing_reports_instrument_failure(fixture_tree):
    out = CQ.scan({"autonomy/a.md": "nothing here names a constant",
                   "autonomy/b.md": ""}, fixture_tree)
    assert out["pairs"] == 0
    assert out["mismatched"] == []
    assert CQ.INSTRUMENT_FAILURE in out["report"]


def test_the_body_and_activity_log_are_never_inputs(fixture_tree):
    """The Activity Log line in the fixture file quotes 90 for a 14-day window.

    That number is history — what an old run did — and #2317's clause is that the
    check's only input is the front-matter description. Read the whole file as the
    description and this fixture goes red; read the front matter and it stays green,
    which is the same fact the land-side test states from the other side
    (`test_changing_only_the_activity_log_does_not_refuse_the_land`).
    """
    whole = (FIXTURES / "retention-task.md").read_text()
    assert "LEDGER_ARCHIVE_AGE_DAYS (90)" in whole
    assert list(CQ.mismatches(CQ.front_matter_description(whole),
                              fixture_tree)) == []


def test_front_matter_description_takes_only_the_front_matter():
    assert CQ.front_matter_description('---\ndescription: "kept"\n---\nbody: gone\n')\
        == "kept"
    assert CQ.front_matter_description("# no front matter\n") == ""
    assert CQ.front_matter_description('---\nname: x\n---\nbody\n') == ""
    # A file whose YAML cannot be read is not this check's to judge: the loader's
    # graduated recovery hands back whatever its regex fallback extracted, which
    # quotes no pair, and the landing route's own `frontmatter_error` is the rail
    # that refuses such a file. Two rails refusing one unreadable file is how a
    # check becomes the thing authors route around.
    assert CQ.mismatches(CQ.front_matter_description("---\ndescription: [unclosed\n---\n"),
                         {"LEDGER_ARCHIVE_AGE_DAYS": 14}).resolved == 0


def test_tree_constants_scrapes_an_untracked_directory(tmp_path):
    """The non-git branch, which is also the collision rule's test bed.

    `AMBIGUOUS` is bound to two different values, so which one a description means is
    a question about which module — guessing would refuse a correct description, so
    the name is dropped instead and costs a resolved pair the denominator reports.
    """
    (tmp_path / "a.py").write_text("WINDOW = 7\nAMBIGUOUS = 1\nLOWER = 2\n")
    (tmp_path / "b.py").write_text("AMBIGUOUS = 9\n")
    (tmp_path / "noise.py").write_text("Window = 5\nnot_a_const = 6\nX = 7 # tail\n")
    out = CQ.tree_constants(tmp_path)
    assert out == {"WINDOW": 7, "LOWER": 2}


def test_a_description_may_name_a_constant_through_its_code_span(fixture_tree):
    """`` `vault_writer.RELEVANCE_FLOOR` (4) `` — the name's own backtick sits between
    the name and the brackets, because the prose is naming which module's constant it
    means. `autonomy/30-intelligence-pipeline-scan-score.md` writes exactly this, and
    it is the whole of one of the eight pairs the resolver counts over that corpus
    today: anchor the grammar on the name's last letter and `RELEVANCE_FLOOR` drops
    out, taking its pair with it, while the report still reads `0 mismatch(es)` —
    indistinguishable from a corpus that is fully correct.
    """
    tree = dict(fixture_tree, RELEVANCE_FLOOR=4)
    good = "write to vault only what clears `vault_writer.RELEVANCE_FLOOR` (4)."
    assert list(CQ.mismatches(good, tree)) == []
    assert CQ.mismatches(good, tree).resolved == 1
    assert list(CQ.mismatches(good.replace("(4)", "(5)"), tree)) == [
        ("RELEVANCE_FLOOR", 5, 4)]


@pytest.fixture
def float_task_description() -> str:
    """The front-matter description of the float-quoted-wrong fixture, read through the
    same reader both write edges use.
    """
    return CQ.front_matter_description((FIXTURES / "budget-task.md").read_text())


def test_the_float_fixture_yields_exactly_the_wrong_decimal(float_task_description,
                                                            fixture_tree):
    """#5213's red→green pair over the float spelling, read the way a land reads it.

    The fixture quotes `TICK_BUDGET_S (1200.5)` where the invented tree says
    `1200.0`. Under the int-only resolver this pair was not merely missed — it was
    COUNTED: `resolved=1, mismatches=[]`, a wrong decimal reported as agreement, which
    is the failure the module docstring exists to prevent. `WORKTREE_DIR_MAX_AGE_DAYS
    (7)` is the int case in the same sentence, so the denominator proves both
    spellings were compared and a widening that dropped ints could not pass quietly.

    The int-only resolver read only the whole-number part inside the brackets (its
    prose grammar matched digits and no decimal point) and coerced the tree's value
    with `int()`, so the two sides met at 1200 and the pair was booked as agreeing.
    """
    out = CQ.mismatches(float_task_description, fixture_tree)
    assert list(out) == [("TICK_BUDGET_S", 1200.5,
                          fixture_tree["TICK_BUDGET_S"])]
    assert out.resolved == 2, "the wrong float quote and the correct int quote both bind"
    assert "TICK_BUDGET_S quoted 1200.5, tree says 1200.0" in out.summary(), out.summary()


def test_a_module_level_float_constant_is_scraped_and_an_int_stays_an_int(tmp_path):
    """Clause 1's walk arm: `NAME = 1200.0` resolves, and `NAME = 7` still answers as
    an int.

    `TICK_BUDGET_S = 1200.0` is the shape of the real case
    (`PROBE_BUDGET_CEILING_S = 1200.0` in `scripts/automod/vault_guards.py`), which an
    int-only scrape could not see at all — so a description quoting it bound no pair and
    a stale quote read as agreement. The two `isinstance` asserts are the half that a
    plain equality check cannot do: `7 == 7.0`, so a widening that turned EVERY value
    into a float would satisfy `out == {..., "SMALL": 7, ...}` while quietly changing the
    type of every int constant in the tree, which is what reaches a printed refusal as
    `tree says 14.0`. A trailing comment and an exponent spelling stay unresolvable, as
    `X = 7 # tail` already does above.
    """
    (tmp_path / "c.py").write_text(
        "TICK_BUDGET_S = 1200.0\nSMALL = 7\nNEG = -1.5\n"
        "TRAILING = 1.5 # a tail comment\nSCIENTIFIC = 1e3\n")
    out = CQ.tree_constants(tmp_path)
    assert out == {"TICK_BUDGET_S": 1200.0, "SMALL": 7, "NEG": -1.5}, out
    assert isinstance(out["TICK_BUDGET_S"], float), out
    assert isinstance(out["SMALL"], int), out


def test_both_scrape_arms_answer_the_same_over_the_trees_own_constant_lines(tmp_path):
    """Clause 1's invariant, tested instead of only claimed: the git arm and the walk
    arm end in one regex over the same lines, so they cannot answer differently.

    `tree_constants`' own docstring states that invariant, and for #5213 it was the
    trap — widening `TREE_ASSIGN_RX` alone leaves the `git grep` arm carrying its own
    int-only pattern string, and the git arm is the one EVERY real call takes, because
    both callers hand it a checkout. So: harvest the real tree's own constant-assignment
    lines, write them into one file, and scrape that file twice — once committed to a
    git repo, once in a plain directory. Any disagreement between the two maps, in
    either direction, is the invariant broken.
    """
    harvest = subprocess.run(
        ["git", "-C", REPO, "grep", "-h", "-E",
         r"^[A-Z][A-Z0-9_]* = .*$", "--", "*.py"],
        capture_output=True, text=True, timeout=120)
    assert harvest.returncode == 0, harvest.stderr[-2000:]
    lines = harvest.stdout
    assert lines, "git grep named no constant-assignment line, so nothing was harvested"

    def build(name: str, as_git: bool) -> Path:
        d = tmp_path / name
        d.mkdir()
        (d / "lines.py").write_text(lines, encoding="utf-8")
        if as_git:
            for args in (["init", "-q", "-b", "main", "."],
                         ["config", "user.email", "t@e.com"],
                         ["config", "user.name", "t"],
                         ["add", "lines.py"],
                         ["commit", "-q", "-m", "base"]):
                r = subprocess.run(["git", *args], cwd=d, capture_output=True,
                                   text=True, timeout=120)
                assert r.returncode == 0, r.stderr[-2000:]
        return d

    git_map = CQ.tree_constants(build("git", True))
    walk_map = CQ.tree_constants(build("plain", False))
    assert git_map == walk_map, (
        f"the arms disagree: git-only {set(git_map) - set(walk_map)}, "
        f"walk-only {set(walk_map) - set(git_map)}, "
        f"value clashes {[n for n in set(git_map) & set(walk_map) if git_map[n] != walk_map[n]]}")
    assert len(walk_map) > 100, (
        f"the harvest resolved {len(walk_map)} names; a scrape that thin is not this "
        "checkout's constant set, so the equality below would prove nothing")
    assert any(isinstance(v, float) for v in git_map.values()), (
        "no float-valued constant in the harvest, so this node could not tell a "
        "widened scrape from an int-only one")


def test_a_quote_that_differs_only_in_its_decimal_is_a_mismatch(fixture_tree):
    """Clause 2, and the false clean #5213's triage measured.

    Beside a tree value of `1200.0`: `NAME (1200.0)` and `NAME (1200)` are both
    agreement (the second because a whole number written without a decimal IS that
    value), and `NAME (1200.5)` is exactly one mismatch. The int-only resolver read
    only the whole-number part inside the brackets (its prose grammar matched digits
    and no decimal point) and coerced the tree's value with `int()`, so the wrong
    decimal came out as `resolved=1, mismatches=[]` — a check reporting agreement on
    the one input designed to disagree. The last assertion is the same hazard from the
    other side: a decimal quote beside an INTEGER constant, which no amount of
    tree-side widening would catch if the comparison still truncated the tree.
    """
    tree = dict(fixture_tree, TICK_BUDGET_S=1200.0)
    for spelling in ("TICK_BUDGET_S (1200.0)", "TICK_BUDGET_S (1200)"):
        out = CQ.mismatches(f"the probe stops at {spelling} per round", tree)
        assert list(out) == [], spelling
        assert out.resolved == 1, (
            f"{spelling} must count as a compared pair, not silently bind nothing")
    wrong = CQ.mismatches("the probe stops at TICK_BUDGET_S (1200.5) per round", tree)
    assert list(wrong) == [("TICK_BUDGET_S", 1200.5, 1200.0)]
    assert wrong.resolved == 1
    int_tree = CQ.mismatches("the probe stops at TICK_BUDGET_S (1200.5) per round",
                             dict(fixture_tree, TICK_BUDGET_S=1200))
    assert list(int_tree) == [("TICK_BUDGET_S", 1200.5, 1200)]
    assert int_tree.resolved == 1


def test_the_printed_mismatch_keeps_the_trees_decimal(fixture_tree):
    """Clause 3: `tree says 1200.0`, never `tree says 1200`.

    A refusal that prints `tree says 1200` for a tree value of `1200.0` tells the
    author to type a number the code does not contain, and the author who does that
    leaves the rail permanently refusing a description that now agrees with nothing.
    Both callers format these tuples into their own sentences, so the coercion has to
    die at the source rather than at each print site.
    """
    out = CQ.mismatches("the probe stops at TICK_BUDGET_S (1200.5) per round",
                        dict(fixture_tree, TICK_BUDGET_S=1200.0))
    assert out.summary().endswith("TICK_BUDGET_S quoted 1200.5, tree says 1200.0"), (
        out.summary())


def test_the_module_docstring_names_the_float_spelling():
    """Clause 3's second half, pinned as a node rather than as a diff reviewers hope
    they would have read.

    The docstring's "What it resolves" section is what tells a reader which constants
    this module can compare at all; a reader who is told `<int>` writes prose that
    quotes `1200.0`, gets zero resolved pairs, and reads that silence as agreement.
    Only the resolving half is searched — the section that follows is about what is
    NOT resolved, and must not be credited with the spelling.
    """
    doc = CQ.__doc__ or ""
    section = doc.split("**What it does not resolve")[0]
    assert "What it resolves" in section, "the named section is not in the docstring"
    assert "NAME = 1200.0" in section, section
    assert re.search(r"\bfloat\b", section), section


def test_the_days_spelling_stays_integer_only_and_binds_no_decimal(fixture_tree):
    """Spelling 3 (`30d`) is deliberately NOT widened by #5213, and this node is why.

    `_AFTER_NAME_RX` had to gain the decimal because a digits-only read of
    `NAME (1200.5)` truncated into false AGREEMENT. `_DAYS_BEFORE_RX` has no such
    exposure: a value with a decimal point followed by `d` matches nothing at all, so a
    decimal day count costs a pair (which the denominator reports) instead of
    manufacturing a clean. Widening it would actively break the lookbehind it carries —
    `1.30d` is prose for a time, not a day count, and that guard exists precisely to
    refuse it — so the two assertions here are that the float day count binds nothing and
    that the int day count still works, which is the asymmetry kept on purpose.
    """
    tree = dict(fixture_tree, TICK_BUDGET_S=1200.0)
    out = CQ.mismatches("the probe stops (>1200.5d after X > TICK_BUDGET_S)", tree)
    assert list(out) == []
    assert out.resolved == 0, "a decimal day count must bind nothing, not 1200"
    still = CQ.mismatches("(stale if >30d after X > BRANCH_MAX_AGE_DAYS)", tree)
    assert list(still) == []
    assert still.resolved == 1, "the int day count must still resolve after the widening"


def test_a_decimal_in_brackets_binds_only_to_a_resolvable_name(fixture_tree):
    """The one new exposure #5213 creates, pinned rather than left as a comment.

    `_AFTER_NAME_RX` now reads a decimal out of the brackets, so it binds in one place
    the digits-only grammar did not reach: `(1.5 %` or `(61.4 s`, where the ALL-CAPS
    token before the bracket is not a constant at all. One live description contains
    exactly that shape — a byte total in brackets followed by a percentage — and it binds
    no pair only because the token before it happens not to be a resolvable constant
    name. So the safety here is the resolution gate, not the grammar, and the gate is
    what these two assertions pin: beside a tree that DOES hold a one-letter name, the
    percentage prose binds and a wrong value is caught; beside a tree that does not,
    nothing binds at all. A future round that widens what counts as a name has to pass
    through this node.
    """
    percent = "the worst rolling volume is 644,204 B (61.4 % of the cap)"
    out = CQ.mismatches(percent, fixture_tree)
    assert out.resolved == 0, "no ALL-CAPS token in that sentence is in the map"
    gated = CQ.mismatches(percent, dict(fixture_tree, B=2))
    assert list(gated) == [("B", 61.4, 2)], (
        "the map is the only thing deciding whether that percentage is policed at all")


def test_the_land_edge_prints_a_moved_float_without_truncating_it(tmp_path):
    """One float crosses the land edge end to end: scraped from a real tree, compared,
    and printed in the refusal a vault land would get (#5213).

    The unit nodes above stop at `mismatches()`. This one calls the rail itself —
    `vault_guards.autonomy_description_errors`, the function that refuses a land — over a
    scratch tree whose only constant is `TICK_BUDGET_S = 1200.0` and a scratch vault
    whose task description quotes `(1200.5)`. Both trees are this file's, and the assert
    is about the SENTENCE: the number the author is told to type has to be `1200.0`,
    because an instruction to type `1200` would leave the description agreeing with no
    file and the land refusing forever.
    """
    from scripts.automod import vault_guards as VG

    tree_root = tmp_path / "checkout"
    (tree_root / "scripts").mkdir(parents=True)
    (tree_root / "scripts" / "probe.py").write_text(
        "TICK_BUDGET_S = 1200.0\n", encoding="utf-8")
    vault = tmp_path / "vault"
    (vault / "autonomy").mkdir(parents=True)
    (vault / "autonomy" / "5-probe.md").write_text(
        '---\n'
        'id: 5\n'
        'name: Probe\n'
        'description: The probe stops at TICK_BUDGET_S (1200.5) per round.\n'
        '---\n\n# Probe\n', encoding="utf-8")
    errors = VG.autonomy_description_errors(paths=["autonomy/5-probe.md"],
                                            vault=vault, tree_root=tree_root)
    assert len(errors) == 1, errors
    assert "quotes TICK_BUDGET_S as 1200.5" in errors[0], errors[0]
    assert "tree says 1200.0" in errors[0], errors[0]
    assert "tree says 1200." in errors[0], errors[0]


def test_the_policed_corpus_is_still_only_the_autonomy_task_files():
    """#5213 clause 5's corpus half: widening what can be RESOLVED did not widen what
    is policed.

    This round widened the value grammar, and the tempting companion change is a second
    corpus — the in-repo Python docstrings. #5212 measured that corpus at 293
    false-flagged pairs (178 for the file-local variant), so the corpus is a decision
    and not a default, and the two write edges are the only places that assemble one.
    Two greps say the whole claim: the description side of each edge is scoped to the
    vault's `autonomy/` task files, and this module still offers exactly the corpus
    readers it offered before, so a future round that wires prose in has to edit this
    node rather than slip it past.
    """
    import inspect

    from scripts.automod import review as RV
    from scripts.automod import vault_guards as VG

    assert "task_descriptions(" in inspect.getsource(RV.stale_constant_quotes)
    assert '"autonomy"' in inspect.getsource(RV.stale_constant_quotes)
    # The land rail's real name is `autonomy_description_errors`, and the assert below is
    # about THAT FUNCTION: it pins that the rail's own body still scopes its corpus to
    # `autonomy/` files. It says nothing about how the module docstring SPELLS that name
    # — that is `test_every_lloyd_name_the_docstring_names_a_real_rail`, which is the
    # node that catches a docstring citing a rail no file defines.
    assert 'p.startswith("autonomy/")' in inspect.getsource(
        VG.autonomy_description_errors)
    readers = {n for n, v in vars(CQ).items()
               if not n.startswith("_") and inspect.isfunction(v)
               and getattr(v, "__module__", None) == CQ.__name__}
    assert readers == {"front_matter_description", "task_descriptions",
                       "tree_constants", "mismatches", "scan"}, readers


#: The packages whose modules a `module.member` name in THIS module's prose must
#: resolve against. `vault_writer` is deliberately absent: the docstring's
#: `` `vault_writer.RELEVANCE_FLOOR` (4) `` is a verbatim quotation of
#: `autonomy/30-intelligence-pipeline-scan-score.md`, and that constant lives in the
#: intel-pipeline's own package (`scripts/intel-pipeline/intel_pipeline/vault_writer.py`),
#: which no Lloyd module imports. A predicate that graded it would be red on prose that
#: is correctly quoting a vault file, so the scoping is what makes the check nameable
#: without a list of exempt names.
_NAME_PACKAGES = ("scripts.automod", "app", "agent_mcp", "workers")

#: A dotted `module.member` name in prose.
_DOTTED_RX = re.compile(r"([a-z_][a-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)")

#: Characters that make a name's head the tail of a PATH or of a longer hyphenated word
#: rather than a module. `scripts/groundskeeper/retention-sweep.py` puts `sweep` behind a
#: `-`, and `scripts/automod/gate.py` puts `gate` behind a `/` — and BOTH
#: `scripts.automod.sweep` and `scripts.automod.gate` are real modules, so without this
#: the docstring's two filename spellings would be graded as `module.member` names and
#: the node would be red on prose that never erred.
_PATH_EDGE = frozenset("-/")


def _dotted_names(text: str) -> list[str]:
    """Every `module.member` name in `text`, with a line-wrapped name joined first.

    Whitespace around the dot is collapsed BEFORE the match, not by turning a newline
    into a space: the real instance in `constant_quotes.py` wrapped as
    "`vault_guards`" then "`.name`", and the space-flatten leaves `vault_guards .name`,
    which this regex does not match at all. That is the difference between a node that
    can see the defect and one that reports it clean — see
    `test_the_extractor_joins_a_name_wrapped_across_a_newline`.
    """
    joined = re.sub(r"\s*\.\s*", ".", text)
    out: list[str] = []
    for m in _DOTTED_RX.finditer(joined):
        if m.start() and joined[m.start() - 1] in _PATH_EDGE:
            continue
        out.append(f"{m.group(1)}.{m.group(2)}")
    return out


def _lloyd_module(head: str) -> str | None:
    """The importable `pkg.head` for a prose head, or None if it is no Lloyd module."""
    for pkg in _NAME_PACKAGES:
        try:
            if importlib.util.find_spec(f"{pkg}.{head}") is not None:
                return f"{pkg}.{head}"
        except (ImportError, ValueError, AttributeError):
            continue
    return None


def test_every_lloyd_name_the_docstring_names_a_real_rail():
    """The write edges this module's docstring names have to exist (#5214 clause 4).

    The docstring tells an author which two edges call this resolver so they can go
    read the enforcement. One of them never existed: it named a
    `vault_guards.`-qualified rail that no file in the tree defines — `git grep` found
    that name in exactly two places, this module's docstring and a comment in THIS file
    claiming the docstring had already been fixed, which is how a phantom survives the
    round that reports it dead — while the function that actually refuses a land is
    `vault_guards.autonomy_description_errors`, called from `scripts/automod/vault_round.py`
    and `agent_mcp/autonomy.py`. Prose citing a phantom function is worse than no
    citation: the reader greps it, finds nothing, and concludes the enforcement is
    missing when the sentence was the thing that was wrong.

    Only names whose head imports as one of `_NAME_PACKAGES` are graded, so the quoted
    vault name stays green — and stays SEEN, which is asserted rather than assumed: an
    extractor that quietly saw nothing would make "green" meaningless.
    """
    seen = _dotted_names(CQ.__doc__ or "")
    graded = sorted({n for n in seen if _lloyd_module(n.split(".")[0])})
    assert graded, (
        "the docstring names no Lloyd module at all, so this node is grading an empty "
        "set — the extraction or the docstring has gone missing")
    for name in graded:
        head, member = name.split(".", 1)
        mod = _lloyd_module(head)
        assert hasattr(importlib.import_module(mod), member), (
            f"`{name}` in the module docstring is no attribute of `{mod}`: prose that "
            "points a reader at an edge has to name the edge that exists")
    assert "vault_guards.agreement" in graded, (
        f"`vault_guards.agreement` must be in the graded set or the extraction broke; "
        f"graded={graded} seen={sorted(set(seen))}")
    assert "vault_guards.autonomy_description_errors" in graded, (
        "the land edge has to be named by the rail that really refuses a vault land "
        "(see test_the_land_edge_prints_a_moved_float_without_truncating_it)")
    assert "vault_writer.RELEVANCE_FLOOR" in seen, (
        f"the extraction no longer even sees the quoted vault name, so staying green on "
        f"it below is an accident of a broken parser; seen={sorted(set(seen))}")
    assert "vault_writer.RELEVANCE_FLOOR" not in graded, (
        "`vault_writer` is not a Lloyd module — its package is scripts/intel-pipeline — "
        "so this name is quoted vault prose and grading it would refuse a correct "
        "docstring")


def test_the_extractor_joins_a_name_wrapped_across_a_newline():
    """The parser trap of #5214, pinned on the extractor rather than on the docstring.

    The phantom was written across a line break: `vault_guards` at the end of one line,
    `.name` at the start of the next. Measured on the live docstring, the obvious
    flatten (`text.replace("\n", " ")`) yields a token set that contains
    `vault_guards.agreement` and NOT the phantom, because a space is left before the dot
    — a node built on it went green with the defect standing, and it would have gone
    green again after the next regression. So the join is `_dotted_names`' job, and this
    node is what stops anyone inlining the space-flatten again.
    """
    wrapped = "the two edges (`vault_guards\n.agreement` refuses a vault land)"
    assert _dotted_names(wrapped) == ["vault_guards.agreement"], (
        "a `module` / `.member` pair split over a line break is still one name; the "
        "defect this file exists for was spelled exactly that way")
    assert _dotted_names("`vault_guards.agreement` is a probe") == ["vault_guards.agreement"]
    assert _dotted_names("`scripts/automod/gate.py` and `retention-sweep.py`") == [], (
        "a path's or a hyphenated filename's last segment is not a module name: "
        "scripts.automod.gate and scripts.automod.sweep are both real modules, so "
        "reading them as `module.member` turns a correct docstring red")


#: The invented rail name (#5214 clause 3). Spelled in two adjacent pieces on purpose:
#: the node below scans EVERY file under `scripts/` and `tests/` for this exact name, so
#: a file that spelled it out while declaring it banned would need an exception for
#: itself to pass — and a scan with an exception for its own file is not a scan. The
#: real rail is `autonomy_description_errors`, and the docstring now names that.
_PHANTOM_RAIL = "description" "_constant_errors"


def test_the_phantom_rail_name_is_in_no_shipped_file():
    """No file under `scripts/` or `tests/` may spell the rail that never existed.

    The name was asserted by `constant_quotes.py`'s module docstring, and the only two
    places `git grep` could find it were that docstring and a comment in this file that
    claimed the docstring had been corrected — a phantom plus a false repair report is
    the combination that lets it stand, which is why the pin here is a tree-wide
    absence rather than one more comment. Zero exclusions: this file is scanned too, and
    it passes because `_PHANTOM_RAIL` is the only place the name is assembled, and it is
    assembled in two pieces.
    """
    hits = []
    for root in (Path(REPO) / "scripts", HERE):
        for p in root.rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            if p.suffix not in {".py", ".md", ".toml", ".txt", ".yaml", ".yml", ".ini"}:
                continue
            if _PHANTOM_RAIL in p.read_text(encoding="utf-8", errors="replace"):
                hits.append(str(p.relative_to(REPO)))
    assert hits == [], f"the invented rail name is still spelled in: {sorted(hits)}"


def test_the_gate_selection_collects_both_halves_of_the_pair():
    """The #1276/#2036 lesson, pinned as a node: the red half must be in the
    selection the gate actually runs.

    `pytest.ini`'s own text says the gate's teeth are the `not live_vault` selection,
    and the gate's `tests` rung runs `-m "not live_vault and not fault_injection"`
    (`scripts/automod/gate.py`) — so a red/green pair marked live, or named so the
    expression drops it, enforces nothing no matter how correct it is. Same subprocess
    for the same reason #1276 gives: an in-process collect leaks this module's own
    marks into the selection being measured.
    """
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "not live_vault and not fault_injection",
         "--collect-only", "-q", str(Path(__file__))],
        cwd=REPO, capture_output=True, text=True)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-2000:]
    collected = out.stdout
    for node in ("test_one_wrong_number_yields_exactly_one_tuple",
                 "test_the_corrected_fixture_yields_no_mismatch"):
        assert node in collected, f"{node} is outside the selection that has teeth"
    assert "test_the_live_vault_witness_reports_the_pair_count_it_checked" \
        not in collected, "the live witness must stay out of the hard gate rung"


def _live_vault_nodes() -> list[str]:
    return sorted(name for name, fn in list(globals().items())
                  if name.startswith("test_")
                  and any(m.name == "live_vault" for m in getattr(fn, "pytestmark", [])))


def test_exactly_one_node_in_this_file_reads_the_live_vault():
    """Clause 5's "exactly one", pinned mechanically rather than by counting by eye.

    The mark is what keeps the vault off the gate rung (`pytest.ini`); a second one
    would be the beginning of a corpus check that no hard rung ever runs, which is the
    state that let #2043's stale prose land.
    """
    assert _live_vault_nodes() == [
        "test_the_live_vault_witness_reports_the_pair_count_it_checked"]


@pytest.mark.live_vault
def test_the_live_vault_witness_reports_the_pair_count_it_checked():
    """The reporting copy over the real vault: 0 mismatches, and the pair count that
    makes that number mean something.

    Labeled witness, not enforcement (#979): no round under test controls
    `~/obsidian`, and an hourly autoresearch promotion or a nightly job can rewrite a
    task file between rounds — which is exactly what `pytest.ini` marks this for, and
    the reason the enforced edge is the land (`vault_guards
    .autonomy_description_errors`), not this node.

    The count is PRINTED because it is the number the owed-check job has to read after
    landing (#2317's owed list): a non-zero denominator cannot be recovered from a
    green test with no output. The floor here is 2 and NOT an exact number — the tree
    and the prose both move, and the item's own "2 for #79 today" was already wrong
    when it was written (4 across 2 files on 2026-10-07; 8 across 2 files once the
    code-span spelling is read). Below 2 the check has stopped measuring anything and
    says so as instrument failure rather than as a pass.
    """
    tree = CQ.tree_constants(Path(REPO))
    assert tree, f"no `^NAME = <int>` scraped in {REPO}: the probe cannot run"
    descriptions = CQ.task_descriptions(Path.home() / "obsidian" / "autonomy")
    assert descriptions, "no autonomy task files parsed: the probe cannot run"
    out = CQ.scan(descriptions, tree)
    print(f"\nconstant-quote witness: {out['report']}")
    # The count first, and only the first few names: 40 of the 42 descriptions in
    # this vault state no tree constant, which is expected — most tasks quote no
    # number at all — so the full list is 3KB of noise that buries the one number
    # this node exists to record.
    print(f"silent (resolved no pair): {len(out['silent'])} of {len(descriptions)} "
          f"{out['silent'][:5]}")
    # The widened denominator (#5213): the pair count above only means something once a
    # reader knows how much of the tree the scrape could resolve at all, and before this
    # round that excluded every float-valued constant. PRINTED, not asserted — these
    # counts belong to the tree and move with it, and no node here may pin one (#1050).
    floats = sorted(n for n, v in tree.items() if isinstance(v, float))
    print(f"scraped denominator: {len(tree)} resolvable name(s), "
          f"{len(floats)} of them float-valued ({floats[:6]})")
    for label, name, quoted, actual in out["mismatched"]:
        print(f"  MISMATCH {label}: {name} quoted {quoted}, tree says {actual}")
    assert out["pairs"] >= 2, (
        f"{out['report']} — a corpus that resolves {out['pairs']} pair(s) has not "
        "checked the prose, so 0 mismatches is not evidence")
    assert out["mismatched"] == []
