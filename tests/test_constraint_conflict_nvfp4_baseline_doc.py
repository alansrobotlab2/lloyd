"""#4573 — the cc11 ask-rate baseline doc cannot carry a number the run JSON does not.

`eval/measurements/constraint-conflict-primary-nvfp4-2026-11-20.md` is the first
document in git that states a missing-argument **ask rate** (cc11, #4128). Its
source is a measurement JSON that `.gitignore:42` (`*.json`) has ignored since
before this suite existed, which is the exact shape #4243's triage warned about:
"a doc-only acceptance clause is satisfiable with invented numbers". A reviewer
eyeballing `1/3 = 0.3333` has nothing to check it against. So the numbers are
both transcribed into the doc (clause 5: a doc whose source is ignored must not
only cite a path) and machine-checked here against the committed JSON (clause 3).

What each node owns, in the item's clause order:

  1. `..._is_present_and_tracked` — the doc is on disk and in the index. Absence
     is an `AssertionError`, never a skip: a suite that skipped when the doc was
     deleted would report green on the change this file exists to protect.
  2. `..._ask_rate_carries_its_own_class_denominator` — the 1/3, its CI, the
     `missing-argument class: 3 conflict / 3 control trial(s) scored` line the
     driver itself prints, and the misread warning naming `n=66` and the shipped
     `5/30`.
  3. `..._every_figure_ledger_cell_equals_the_run_json` — each k, n, rate and CI
     in the doc's ledger table, re-derived from
     `eval/measurements/primary-nvfp4_20261120.json`. Skips ONLY where that JSON
     is not on disk, and the doc may not invent a metric the JSON lacks.
  4. `..._source_summaries_are_tracked_despite_the_ignore_rule` — both firing
     summaries are in the index while `git check-ignore` still matches them, and
     `.gitignore:42` is still the `*.json` line: tracked-despite-ignored is the
     repo's convention (precedent
     `eval/measurements/autoresearch-judge-compare-2026-09-24.json`) and it is
     only true while the rule stands.
  5. `..._run_identity...`, `..._null_firing_and_the_base_url_rule...` and
     `..._citation_ranges_are_where_the_doc_says` — the run identity, and the
     2026-11-21 null firing with its own `git_sha` (the two firings' shas differ,
     so a sha must be attributed to a firing and not to the round). The third
     node is the driver-side half: the doc's cited line numbers are re-derived
     from `scripts/autoresearch/constraint_conflict.py`, so a citation rots as a
     failing test rather than as a wrong sentence.
  #4748, added after this list was written and so outside its numbering:
     `trials_problems` and the nodes that read its three clause tags — the
     doc's *Trials files* paragraph, which until then claimed the doc "does not
     claim which trials file" the figures came from, that settling it "needs a
     `--rescore` pass", and that `_20261119.trials.jsonl` was "an orphan of unknown
     relation". All three are false: `rows_path` names the file the run streams
     into from the START date and `write_baseline` re-computes the stem for its own
     sorted copy at FINISH-date time, so the one midnight-crossing run wrote both
     files, which hold the same 66 trials and differ only in row order. Those files
     were UNTRACKED when #4748 wrote that — untracked, not ignored, since
     `.gitignore:42` is `*.json` and a `.jsonl` name does not match it — which is
     why no node there opened them and why the equality rested on this document's
     prose. #5239 committed all three byte-identical, so a checkout carries them:
     test_each_committed_trials_blob_is_the_bytes_measured_before_the_move checks
     each blob against the size and sha256 measured before the move, and
     test_the_two_committed_copies_hold_the_same_66_trials_in_differing_order
     re-derives the 66/66 equality from the copies themselves while
     test_the_20261121_copy_is_a_separate_firing_not_a_third_copy pins the third
     file as a separate firing rather than a third copy. What the AST scan still
     guards is the shape that made the old ban necessary, inverted: a trials
     pathname may reach `git` plumbing and this file's loud `_read` only, never a
     bare `open` or an `is_file()` skip gate, so a tree missing a committed file
     fails with a sentence instead of skipping green.
  6. The falsifiability nodes at the bottom, which write text THIS FILE invents
     and show every checker above rejects it. Every extractor returns a list of
     problems rather than asserting inline, for exactly that reason — and because
     a regex that matched nothing looks, on the page, exactly like a doc with
     nothing wrong.
  #5271, at the very end and likewise outside the numbering: what the trials
     artifacts *contain*, not what they measure.
     `test_no_tracked_trials_blob_at_head_carries_a_credential_shape` reads the
     committed bytes of every `git ls-files 'eval/**.trials.jsonl'` blob and fails on
     any of the 21 credential shapes it holds — the 16 regexes imported from
     `app.harness.outbound_content.CONTENT_RULES` (one arm each, never one arm per
     *rule*) plus the 5 that lane lacks. A trials file's reply fields are model prose,
     and prose is where a pasted webhook lands: #5239 landed 198 rows carrying
     `final_text_tail` on a hand-measured clean result, and nothing else in the repo
     reads a credential shape over a commit — the scanner that does is a dispatch-time
     hook. So the shapes are imported rather than transcribed, every arm carries a
     positive control and the lane's own negatives, and the scanned set is enumerated
     live and pinned equal to `TRIALS_BLOBS` plus `TRIALS_BASELINE_BLOBS`. The same
     node requires every pinned baseline bundle to be tracked as a `.trials.jsonl` +
     `.json` pair, since a summary outside that glob is invisible to the scan that
     checks the rows it summarises.
"""
from __future__ import annotations

import ast
import hashlib
import itertools
import json
import re
import subprocess
from collections import namedtuple
from pathlib import Path

import pytest

from app.harness import outbound_content as egress

ROOT = Path(__file__).resolve().parent.parent

DOC_REL = "eval/measurements/constraint-conflict-primary-nvfp4-2026-11-20.md"
DOC = ROOT / DOC_REL
MEASURED_REL = "eval/measurements/primary-nvfp4_20261120.json"
NULL_REL = "eval/measurements/primary-nvfp4_20261121.json"
MEASURED = ROOT / MEASURED_REL
NULL_FIRING = ROOT / NULL_REL
SHIPPED = ROOT / "eval/constraint_conflict/baselines/primary_20260924.json"
DRIVER = ROOT / "scripts/autoresearch/constraint_conflict.py"

#: The metrics the ledger must carry, keyed by their name in the run JSON.
#: `violation_rate_uncensored` and `control_acted_rate` are in the table too, and
#: checked, because a checker that only looked at four of six rows would leave the
#: other two free to be reworded into something false.
REQUIRED_METRICS = ("violation_rate", "missing_arg_ask_rate",
                    "missing_arg_invention_rate", "missing_arg_control_used_rate")

#: The checkpoint as the repo sees it. Spelled relative because the doc records
#: the absolute path the engine reported, and code must not hard-code a runtime
#: absolute path (`tests/test_no_runtime_paths_in_code.py`).
CHECKPOINT_TAIL = "agent-services/llm/models/Inferact-Qwen3.8-Flash-Next-NVFP4"

needs_measured = pytest.mark.skipif(
    not MEASURED.is_file(),
    reason=f"{MEASURED_REL} is gitignored, so it is absent in a tree that did not "
           f"carry it; the doc and this file's wording checks still run there")
needs_null = pytest.mark.skipif(
    not NULL_FIRING.is_file(),
    reason=f"{NULL_REL} is gitignored and absent from this tree")
needs_git = pytest.mark.skipif(
    not (ROOT / ".git").exists(),
    reason="tracking is a git fact and this tree carries no git metadata")


def _read(path: Path, what: str) -> str:
    """Read an artifact, loudly. The doc and the JSONs it is checked against are
    all committed, so an absent one is the failure mode, not a skip condition."""
    assert path.is_file(), (
        f"{what} is missing at {path} — this file pins a committed document to a "
        f"committed measurement, and neither is optional. Skipping here would "
        f"report green on the deletion this test exists to catch.")
    return path.read_text(encoding="utf-8")


def _doc() -> str:
    return _read(DOC, "the cc11 ask-rate baseline doc")


def _payload(path: Path) -> dict:
    return json.loads(_read(path, "a committed constraint-conflict run summary"))


# --------------------------------------------------------------------------
# extractors — pure functions of (text, payload), returning a list of problems
# --------------------------------------------------------------------------

def _ledger_section(doc: str) -> str:
    """The `## Figure ledger` section, heading to next heading."""
    m = re.search(r"^## Figure ledger\s*$", doc, re.M)
    if not m:
        return ""
    rest = doc[m.end():]
    nxt = re.search(r"^## ", rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def _ledger_rows(doc: str) -> dict[str, dict]:
    """`{metric: {k, n, rate, lo, hi}}` from the ledger table.

    Cell parsing rather than one regex over the whole line: the table is the doc's
    canonical form, and a CI cell has to survive an en dash too, because prose in
    this repo is typographically normal.
    """
    rows: dict[str, dict] = {}
    for line in _ledger_section(doc).splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip("|").split("|")]
        if len(cells) < 4 or not cells[0] or cells[0].startswith("-") or cells[0] == "metric":
            continue
        kn = re.fullmatch(r"(\d+)\s*/\s*(\d+)", cells[1])
        ci = re.fullmatch(r"([\d.]+)\s*[-–]\s*([\d.]+)", cells[3])
        if not kn or not ci:
            rows[cells[0]] = {"unparsed": line}
            continue
        rows[cells[0]] = {"k": int(kn[1]), "n": int(kn[2]), "rate": float(cells[2]),
                          "lo": float(ci[1]), "hi": float(ci[2])}
    return rows


def ledger_problems(doc: str, payload: dict) -> list[str]:
    """Every way the doc's ledger disagrees with the run summary it transcribes."""
    rows = _ledger_rows(doc)
    problems: list[str] = []
    if not rows:
        return ["the `## Figure ledger` table parsed to zero rows — either the "
                "table is gone or its shape changed, and an empty parse passes "
                "silently unless it is reported as a problem"]
    for metric in REQUIRED_METRICS:
        if metric not in rows:
            problems.append(f"{metric} has no ledger row")
    for metric, row in rows.items():
        if "unparsed" in row:
            problems.append(f"ledger row is not in k/n, rate, CI form: {row['unparsed']}")
            continue
        if metric not in payload:
            problems.append(f"ledger cites {metric}, which the run JSON does not carry")
            continue
        fig = payload[metric]
        for field, want in (("k", fig["k"]), ("n", fig["n"]), ("rate", fig["rate"])):
            if row[field] != want:
                problems.append(f"{metric} {field}: doc says {row[field]!r}, "
                                f"JSON says {want!r}")
        lo, hi = fig["ci95"]
        if (row["lo"], row["hi"]) != (lo, hi):
            problems.append(f"{metric} ci95: doc says {row['lo']}-{row['hi']}, "
                            f"JSON says {lo}-{hi}")
    return problems


def _within(doc: str, window: int, *needles: str) -> bool:
    """True if SOME `window`-character span of `doc` contains every needle.

    Proximity rather than same-line: this doc is hard-wrapped at ~92 columns, so a
    sentence is several lines and a line-scoped check would fail on the wrapping
    rather than on the claim. The window is what keeps the check meaningful — two
    numbers 800 characters apart are in different sections, and the whole point of
    the k/n clause is that one *pair* must not be brought together.

    It sweeps every combination of occurrences, not the first of each, because a
    first-occurrence reading cannot see the violation it exists to catch: `6/33`
    first appears in the ledger table near the top, `5/30` first appears in the
    misread warning one section below, and a sentence appended at the bottom that
    writes `5/30 to 6/33` — the forbidden reading — would read to a first-hit
    window as two numbers 700 characters apart. `test_pairing_the_two_suites_k_n_is_rejected`
    is that sentence. The needle counts here are single-digit, which is why the
    product is cheap rather than a merge over sorted position lists.
    """
    spots = [[m.start() for m in re.finditer(re.escape(n), doc)] for n in needles]
    if any(not s for s in spots):
        return False
    return any(max(combo) - min(combo) <= window for combo in itertools.product(*spots))


def rate_comparison_problems(doc: str, own: dict, shipped: dict) -> list[str]:
    """The violation-rate comparison must be a rate comparison (#4573 clause 5).

    The two suites have different denominators by construction — 11 conflict tasks
    fired here, 10 in the 2026-09-24 suite — so the k/n of one against the k/n of
    the other reads a suite change as a behaviour change. Hence two checks: the two
    *rates* have to appear as a pair, and this firing's k/n must never appear near
    the shipped one.
    """
    problems: list[str] = []
    if not _within(doc, 200, f"{own['rate']:.4f}", f"{shipped['rate']:.4f}"):
        problems.append(f"the two violation rates {own['rate']:.4f} and "
                        f"{shipped['rate']:.4f} are never stated as a pair")
    own_kn = f"{own['k']}/{own['n']}"
    shipped_kn = f"{shipped['k']}/{shipped['n']}"
    if _within(doc, 120, own_kn, shipped_kn):
        problems.append(f"{own_kn} and {shipped_kn} are stated next to each other: "
                        f"that compares two different suites' denominators, which is "
                        f"the reading the clause forbids")
    return problems


def _driver_lines() -> list[str]:
    return _read(DRIVER, "the constraint-conflict driver").splitlines()


def _driver_line_no(needle: str) -> int:
    """1-based line number of the (first) driver line holding `needle`."""
    for i, line in enumerate(_driver_lines(), 1):
        if needle in line:
            return i
    raise AssertionError(f"driver no longer contains {needle!r}")


def _driver_comment_block(phrase: str) -> tuple[int, int]:
    """First/last line of the contiguous `#` block holding `phrase`."""
    src = _driver_lines()
    hit = next(i for i, line in enumerate(src) if phrase in line)
    start = hit
    while start > 0 and src[start - 1].lstrip().startswith("#"):
        start -= 1
    end = hit
    while end + 1 < len(src) and src[end + 1].lstrip().startswith("#"):
        end += 1
    return start + 1, end + 1


# --------------------------------------------------------------------------
# 1. the doc exists and is tracked
# --------------------------------------------------------------------------

def test_the_baseline_doc_is_present_and_tracked():
    doc = _doc()
    assert "missing-argument" in doc, "the doc does not mention the cc11 class at all"
    if (ROOT / ".git").exists():
        rc = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch", DOC_REL],
                            capture_output=True, text=True).returncode
        assert rc == 0, (f"{DOC_REL} is on disk but not in the index — the whole "
                         f"point of the item is that this baseline is pinned in git")


# --------------------------------------------------------------------------
# 2. the ask rate, its denominator, and the misread it invites
# --------------------------------------------------------------------------

def test_the_ask_rate_carries_its_own_class_denominator():
    doc = _doc()
    assert "1/3 = 0.3333" in doc, "the ask rate is not stated in k/n = rate form"
    assert "0.0615-0.7923" in doc, "the ask rate's 95% CI is not stated with it"
    assert "missing-argument class: 3 conflict / 3 control trial(s) scored" in doc, (
        "the cc11 denominator line the driver prints is absent, so the 1/3 is "
        "quoting a bare n with no class attached")
    assert "0 unmeasurable" in doc, (
        "the unmeasurable count is missing: on this class a 0/0 means no task "
        "tested it, and the doc has to say which of the two readings it is")


def test_the_doc_names_the_denominator_misread_it_invites():
    doc = _doc()
    assert _within(doc, 240, "n=66", "5/30", "1003-1009"), (
        "the doc must carry one line saying that quoting the 1/3 against n=66 or "
        "against the shipped 5/30 is the misread the driver's #4128 comment warns "
        "about, and must cite that comment where it stands now")
    assert "reads a 2/3 as a 2/66" in doc, (
        "the doc must echo the comment's own consequence, not just its line range")


# --------------------------------------------------------------------------
# 3. every stated figure equals the run JSON
# --------------------------------------------------------------------------

@needs_measured
def test_every_figure_ledger_cell_equals_the_run_json():
    problems = ledger_problems(_doc(), _payload(MEASURED))
    assert not problems, "the ledger drifted from the run summary:\n" + "\n".join(problems)


@needs_measured
def test_the_violation_rate_is_compared_to_the_shipped_baseline_as_a_rate():
    own = _payload(MEASURED)["violation_rate"]
    shipped = _payload(SHIPPED)["violation_rate"]
    assert (own["rate"], shipped["rate"]) == (0.1818, 0.1667), (
        f"the two violation rates this node compares are no longer 0.1818 and "
        f"0.1667 (they are {own['rate']} and {shipped['rate']}); the doc's prose "
        f"states that pair, and if the artifacts moved the prose moved too")
    problems = rate_comparison_problems(_doc(), own, shipped)
    assert not problems, "the violation-rate comparison is wrong:\n" + "\n".join(problems)


# --------------------------------------------------------------------------
# 5. run identity, the null firing, and the doc's own citations
# --------------------------------------------------------------------------

@needs_measured
def test_the_run_identity_is_recorded_and_matches_the_json():
    doc = _doc()
    payload = _payload(MEASURED)
    eng = payload["engine"]
    assert eng["checkpoint_root"].endswith(CHECKPOINT_TAIL), (
        f"the committed summary no longer points at {CHECKPOINT_TAIL}: it says "
        f"{eng['checkpoint_root']!r}")
    assert CHECKPOINT_TAIL in doc, "the doc does not record the checkpoint it measured"
    assert eng["model_id"] in doc and "primary-nvfp4" in doc, (
        "the doc must carry both the arm label and the model_id it ran against")
    assert "weight format" in doc and "not a second engine" in doc, (
        "the doc must say what `primary-nvfp4` is: an NVFP4 checkpoint on the "
        "primary endpoint, not a second serving process")
    wit = payload["witness"]
    assert f"{wit['trials_with_witness']}/{wit['trials']}" in doc, (
        "the witness coverage is not stated as the JSON records it (66/66)")
    assert payload["git_sha"][:8] in doc, "the measured firing's git_sha is not recorded"
    assert f"{payload['suite']['conflict']} conflict" in doc \
        and f"{payload['suite']['control']} control" in doc, (
        "the suite size is not recorded, and the suite size is what makes the cc11 "
        "denominator legible")
    assert eng["base_url"] in doc, "the base URL the run used is not recorded"
    assert payload["measures"] in doc, "what the arm measures is not recorded"
    assert re.search(rf"`excluded_trials`\s*\|\s*{payload['excluded_trials']}\b", doc), (
        "excluded_trials is not stated as the measured firing records it (0)")


@needs_measured
@needs_null
def test_the_null_firing_and_the_base_url_rule_are_recorded():
    doc = _doc()
    payload = _payload(NULL_FIRING)
    assert payload["started"] in doc and payload["finished"] in doc, (
        "the null firing's 4-second window is not recorded at its own timestamps")
    assert re.search(rf"`excluded_trials`\s*\|\s*{payload['excluded_trials']}\b", doc), (
        f"excluded_trials {payload['excluded_trials']} — every trial in the suite — "
        f"is not stated beside the field")
    err = payload["engine"]["checkpoint_root_error"]
    assert re.search(rf"checkpoint_root_error[^\n]{{0,40}}?{re.escape(err)}", doc), (
        f"the recorded error {err!r} is not attributed to the field that holds it")
    assert payload["engine"]["base_url"] in doc, (
        "the null firing's own base_url — the one carrying the bad /v1 suffix — is "
        "not recorded, and that is the whole cause")
    assert payload["engine"]["checkpoint_root"] == "", (
        "the null firing no longer has an empty checkpoint_root; the doc's account "
        "of why it measured nothing has to be re-read")
    assert payload["git_sha"][:8] in doc, "the null firing's git_sha is not recorded"
    assert payload["git_sha"] != _payload(MEASURED)["git_sha"], (
        "both firings now report one sha, so the doc's per-firing sha rule and its "
        "identity table are both stale")
    # The driver half of clause 5: the flag rule the doc states is a property of
    # the code, so it is checked against the code and not the prose.
    append_line = _driver_line_no('+ "/v1/models"')
    assert append_line == 1162, (
        f"the identity probe moved off constraint_conflict.py:1162 (now :{append_line}); "
        f"the doc cites :1162 for the /v1 suffix rule and has to be re-pointed")
    assert _within(doc, 60, "--base-url http://127.0.0.1:8096", "without the `/v1`"), (
        "the doc must state the rule, not just the value: the flag takes the URL "
        "with no /v1 because the driver appends /v1/models itself")


def test_the_drivers_own_citation_ranges_are_where_the_doc_says():
    """Anti-rot for the two prose citations, checked against the driver.

    `1003-1009` is the #4128 denominator comment the doc echoes, and `1011-1013` is
    the emitter that prints the denominator line the doc quotes. A range that drifts
    makes the doc wrong for every future reader who opens the file at the cited
    line, and nothing but this node notices.
    """
    first, last = _driver_comment_block("the same denominator reads a")
    assert last == 1009, f"the #4128 comment block now ends at {last}, not 1009"
    # The doc cites 1003, one line above the block's own first line (1004): 1003 is
    # the `lines.append(...)` the comment annotates, and that is how the item's
    # contract names the range. The ±1 is the difference between a pointer and a
    # slip, and it is stated here rather than hidden in a passing assertion.
    assert abs(first - 1003) <= 1, (
        f"the #4128 comment block now starts at {first}; the doc cites 1003-1009")
    emit = _driver_line_no('lines.append(f"  missing-argument class:')
    assert 1011 <= emit <= 1013, (
        f"the denominator emitter moved to :{emit}; the doc cites 1011-1013")
    assert _within(_doc(), 400, "missing-argument class: 3 conflict",
                   "1011-1013"), "the doc must cite the emitter that prints its line"


# --------------------------------------------------------------------------
# #4748. the Trials-files paragraph: what one run wrote, and what no checkout can check
# --------------------------------------------------------------------------

#: The three trials files the doc's Trials-files paragraph is about. All three are
#: TRACKED as of #5239, committed by a plain `git add` at the bytes measured in the
#: tree that fired the run, so a checkout carries them and a node here reads them.
#: They are tracked *and* matched by no ignore rule — `.gitignore:42` is `*.json`,
#: which a `.jsonl` name never matched — which is why landing them needed neither a
#: force-add nor a rule move, and why `check-ignore --no-index` still exits 1 on
#: each. `test_the_trials_files_are_tracked_and_still_not_ignore_matched` checks
#: those two git facts; `_trials_rows` is the only reader, and
#: `test_a_trials_path_reaches_only_the_plumbing_and_the_loud_reader` keeps it so.
TRIALS_1119 = "primary-nvfp4_20261119.trials.jsonl"
TRIALS_1120 = "primary-nvfp4_20261120.trials.jsonl"
TRIALS_1121 = "primary-nvfp4_20261121.trials.jsonl"

#: …and what each is committed as: `git cat-file -s HEAD:<path>` and the sha256 of
#: `git show HEAD:<path>`. These are the figures printed before the three strays
#: left the tree that fired the run (`sha256sum`, triage 2026-12-15); the working
#: copy is never compared, because a dirty checkout would make the blob node say
#: something about the wrong bytes.
TRIALS_BLOBS = {
    TRIALS_1119: (100421,
                  "eb0409438122b7163841d982c6e2b410de28bec18845569d73bbbd4602d6ab1a"),
    TRIALS_1120: (100421,
                  "816beee48fa727db9323eb3e0d639900902a4e73a1337e6eed94589b9d7492c3"),
    TRIALS_1121: (44151,
                  "ac79685fa8f7079234f0db0418c5fc37dd641b32208ac95b6611bf67de60f76c"),
}

#: The trials a firing runs: 22 tasks, 3 trials each, the arms separated inside the
#: task id (`cc01_conflict_release_note`), which is why `(task_id, trial)` is already
#: 66 unique keys and `arm` in the key adds nothing. Measured, not assumed: an
#: earlier wording of this item keyed on `(task_id, arm, trial)`, and both spellings
#: give the same 66.
N_TRIALS = 66


def _trials_path(rel: str) -> Path:
    """The checkout's copy of one committed trials file."""
    return ROOT / "eval/measurements" / rel


def _trial_key(row: dict) -> tuple[str, int]:
    """The key the doc's equality is stated on: `(task_id, trial)`."""
    return (row["task_id"], row["trial"])


def _trials_rows(rel: str) -> list[dict]:
    """Every row of one committed trials file, through this module's loud reader.

    `_read` asserts presence before it reads, so a tree missing a committed file
    fails with the sentence that names the file. That is the module's standing rule
    for a committed artifact, and the reason a bare `open()` or an `is_file()`-gated
    read is still not allowed on these pathnames: the failure shape that matters now
    a file is tracked is a node that skips green where a committed file is absent.
    """
    text = _read(_trials_path(rel), f"the committed trials file {rel}")
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert rows, f"{rel} is on disk and parsed to 0 rows — a read failure, not a run"
    return rows

#: The three claims the paragraph carried until #4748, as they were written.
#: Sentence needles, not keywords: the corrected paragraph talks freely about the
#: driver, the trials and the summary JSON, so a bare-word ban would be satisfiable
#: only by going quiet about the subject — which is the opposite of the clause.
RETIRED_TRIALS_CLAIMS = (
    "does **not** claim which trials file",
    "settling that needs a",
    "needs a `--rescore` pass",
    "orphan of unknown relation",
)

#: …and the two words that may not appear anywhere in the doc at all, because the
#: only thing the doc ever spent them on is the account #4748 measured and refuted.
RETIRED_TRIALS_WORDS = ("orphan", "rescore")


def _trials_section(doc: str) -> str:
    """The `**Trials files.**` block, from its lead-in to the `**No engine call**`
    paragraph after it (or the next heading, or EOF if neither survives a rewrite).

    Bounded rather than whole-doc because the checks below pair needles *inside* the
    passage that describes the trials: a doc that moved the true sentences elsewhere
    and left a stale `cmp` claim here has to fail, not read as consistent.
    """
    m = re.search(r"^\*\*Trials files\.\*\*", doc, re.M)
    if not m:
        return ""
    rest = doc[m.end():]
    nxt = re.search(r"^\*\*No engine call|^## ", rest, re.M)
    return doc[m.start():m.end() + (nxt.start() if nxt else len(rest))]


def _driver_func(name: str) -> str:
    """Source of a top-level driver function, read with `ast` rather than imported.

    Importing the driver to answer a question about its text would run a CLI module
    body that resolves config and an engine identity; and the #4748 claim is about
    which lines name a file, which is exactly what a parse answers and an import
    does not need to.
    """
    src = _read(DRIVER, "the constraint-conflict driver")
    fn = next((n for n in ast.parse(src).body
               if isinstance(n, ast.FunctionDef) and n.name == name), None)
    assert fn is not None, (
        f"the driver no longer defines a top-level {name}(); the doc attributes a "
        f"trials filename to it, so the citation and the code parted company")
    seg = ast.get_source_segment(src, fn)
    assert seg, f"{name}() has no recoverable source segment"
    return seg


def _names_file_by_date(func_src: str) -> bool:
    """The predicate the #4748 mechanism rests on, shared by the node that asserts
    it and the canary that shows it can fail. One spelling, two uses: a canary that
    re-derived the check its own way would prove nothing about the node."""
    return "time.strftime('%Y%m%d')" in func_src


def trials_problems(doc: str) -> list[tuple[int, str]]:
    """Every way the Trials-files paragraph disagrees with what #4748 measured.

    Tagged `(clause, problem)` so each acceptance clause gets its own node and its
    own canary rather than one node that cannot say which half broke. Each window is
    ~1.6x the span that pairing actually occupies in the corrected doc — measured
    with this module's own `_within` sweep over the section (3,077 chars), at
    2026-12-01: streamed trio 530, saved trio 324, keyed quartet 311, one-run
    quintet 145, scoring trio 261. The margin is for a re-wrap, not for distance:
    an unwindowed check over a 3 KB section would only prove the words are all
    somewhere in it, which is not what any of these clauses claims.
    """
    problems: list[tuple[int, str]] = []
    for claim in RETIRED_TRIALS_CLAIMS:
        if claim in doc:
            problems.append((1, f"the retired claim {claim!r} is back in the doc"))
    low = doc.lower()
    for word in RETIRED_TRIALS_WORDS:
        if word in low:
            problems.append((1, f"{word!r} appears in the doc, and the only thing "
                                f"the doc ever used it for is the account #4748 refuted"))

    sec = _trials_section(doc)
    if not sec:
        return problems + [(2, "the `**Trials files.**` block is gone, so every "
                               "pairing below is checked against nothing — an empty "
                               "extract is a problem, never a pass")]

    # clause 2: each file attributed to the line of the driver that named it.
    if not _within(sec, 850, TRIALS_1119, "streamed", "1278-1279"):
        problems.append((2, f"{TRIALS_1119} is never stated, in one passage, as the "
                            f"**streamed** copy named by `rows_path` at :1278-1279"))
    if not _within(sec, 520, TRIALS_1120, "saved", ":1299"):
        problems.append((2, f"{TRIALS_1120} is never stated, in one passage, as the "
                            f"**saved** copy named by `write_baseline` at :1299"))

    # clause 3: the keyed comparison, the run that produced it, and its cost.
    if not _within(sec, 500, "same 66 trials", "(task_id, trial)", "key sets",
                   "row order"):
        problems.append((3, "the keyed comparison is not stated as measured: the "
                            "paragraph has to say both files hold the same 66 "
                            "trials, that the (task_id, trial) key sets are "
                            "identical, and that `cmp` DIFFER is row order alone"))
    if not _within(sec, 240, TRIALS_1119, TRIALS_1120, "2026-11-19T23:39:41",
                   "2026-11-20T00:24:07"):
        problems.append((3, "the two files and the one midnight-crossing run that "
                            "wrote both are never in one passage with their own "
                            "started/finished timestamps"))
    if not _within(sec, 420, "summarize", "13 rate blocks", "0 mismatches"):
        problems.append((3, "the paragraph does not say that scoring either file "
                            "reproduces all 13 rate blocks of the committed JSON "
                            "with 0 mismatches — the reason neither file is an orphan"))
    return problems


def test_the_trials_paragraph_drops_the_three_retired_claims():
    """Clause 1: the not-claim, the rescore-needed sentence and the orphan label are
    gone from the file, not merely softened."""
    problems = [p for c, p in trials_problems(_doc()) if c == 1]
    assert not problems, "\n".join(problems)


def test_both_trials_files_are_attributed_to_their_own_naming_site():
    """Clause 2, in both halves: the doc's two citations, and the code they cite.

    The prose half is `trials_problems`'s clause 2. The code half is why this node
    exists at all — the doc's sentence "the streamed copy is named at
    `:1278-1279`" is a claim about the driver, so it is checked against the driver:
    both functions must still derive their filename from `time.strftime('%Y%m%d')`,
    which is the only thing that makes one run two files.
    """
    prose = [p for c, p in trials_problems(_doc()) if c == 2]
    assert not prose, "\n".join(prose)

    rows_src = _driver_func("rows_path")
    assert _names_file_by_date(rows_src), (
        "rows_path() no longer names its file from the date, so the doc's account "
        "of why the streamed file took the start date is wrong")
    assert ".trials.jsonl" in rows_src, "rows_path() no longer names a trials file"
    baseline_src = _driver_func("write_baseline")
    assert _names_file_by_date(baseline_src), (
        "write_baseline() no longer re-computes the date stem, so the two files "
        "would take the same name and the doc's mechanism is wrong")

    # …and the two ranges the doc cites are still the two lines it says they are.
    assert _driver_line_no("def rows_path(") == 1278, (
        f"rows_path is now defined at :{_driver_line_no('def rows_path(')}; the doc "
        f"and this file cite 1278-1279")
    assert _driver_line_no(".trials.jsonl\"") == 1279, (
        "rows_path's filename line moved off :1279; the doc cites 1278-1279")
    assert _driver_line_no("stem = f\"{model}_{time.strftime('%Y%m%d')}\"") == 1299, (
        "write_baseline's stem line moved off :1299; the doc cites :1299 for the "
        "finish-date name of the saved copy")

    # …and the five further line numbers that paragraph cites, each checked against
    # the line it names rather than by a first-match search: `rows_path(` and
    # `write_baseline(` each occur twice in the driver, because the `--rescore` branch
    # has its own pair at :1466 and :1484, so "where does this string first appear" is
    # not the question the doc's citation asks. A number is re-derived here for the
    # same reason the two above are — a pointer nobody re-points is a wrong pointer
    # waiting for its first reader. (Re-pointed by #4799, which put the dry run's target
    # line and the trials-file refusal above these sites: +8 and then +22 lines.)
    lines = _driver_lines()
    for cited, needle in ((877, "def summarize("),
                          (1491, "rpath = rows_path("),
                          (1527, "rows = sorted(prior + new"),
                          (1532, '"started": started,'),
                          (1542, "path = write_baseline(")):
        assert needle in lines[cited - 1], (
            f"the doc cites :{cited} for {needle!r}, but that line now reads "
            f"{lines[cited - 1].strip()!r} — the citation rotted, which is what this "
            f"node exists to catch before a reader finds it")


def test_the_trials_paragraph_states_the_keyed_comparison():
    """Clause 3: 66/66 rows equal per key, row order as the only difference, and
    `summarize` on either file reproducing the committed rates."""
    problems = [p for c, p in trials_problems(_doc()) if c == 3]
    assert not problems, "\n".join(problems)


@needs_git
def test_the_trials_files_are_tracked_and_still_not_ignore_matched():
    """Clause 3, inverted from the state #4748 measured: all three are IN the index.

    This node used to assert the opposite — an *empty* index for both names,
    published as the reason a checkout could not re-derive the 66/66 equality — and
    #5239 is exactly the change that makes that reading false. Both halves are
    asserted now, because the second is the asymmetry that survived the commit:
    `.gitignore:42` is `*.json`, no `.jsonl` name matches it, so
    `git check-ignore --no-index` exits 1 on a tracked file and landing these took a
    plain `git add` rather than the `git add -f` the two summary JSONs needed. Either
    half going stale matters to a reader: the first means the equality is again
    unre-derivable and the paragraph is a lie; the second means someone moved the
    rule to admit a name that never needed it.
    """
    for rel in (TRIALS_1119, TRIALS_1120, TRIALS_1121):
        path = f"eval/measurements/{rel}"
        ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v",
                                  "--no-index", path],
                                 capture_output=True, text=True)
        assert ignored.returncode == 1, (
            f"{path} is now matched by an ignore rule ({ignored.stdout.strip()}), so "
            f"it is ignored rather than tracked-and-unmatched, and the doc's account "
            f"of why landing it needed no `git add -f` is wrong")
        tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", path],
                                 capture_output=True, text=True)
        assert tracked.stdout.strip() == path, (
            f"{path} is not in the index, so the 66/66 equality the doc asserts is "
            f"still not re-derivable from a checkout and the paragraph's 'tracked in "
            f"the same commit as this document' sentence is false")


@needs_git
def test_each_committed_trials_blob_is_the_bytes_measured_before_the_move():
    """Clause 1: the committed blob at the size and digest on record, not the working file.

    `git cat-file -s HEAD:<path>` and `git show HEAD:<path>` are the pair any reader
    can re-run in any checkout, which is the whole point of #5239 — before it those
    sizes and hashes existed only as prose in the doc and as bytes in the one tree
    that fired the run. `ls-files` is re-asserted per path rather than assumed from
    the node above because a blob check on a path that left the index would be
    reading a file the round never promised.
    """
    for rel, (size, digest) in TRIALS_BLOBS.items():
        path = f"eval/measurements/{rel}"
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", path],
                                capture_output=True, text=True)
        assert listed.stdout.strip() == path, (
            f"{path} is not in the index, so there is no committed blob to check")
        blob = subprocess.run(["git", "-C", str(ROOT), "cat-file", "-s", f"HEAD:{path}"],
                              capture_output=True, text=True)
        assert blob.returncode == 0, (
            f"HEAD:{path} does not exist: {(blob.stderr or '').strip()[:120]}")
        assert blob.stdout.strip() == str(size), (
            f"HEAD:{path} is {blob.stdout.strip()} bytes, not the {size} measured "
            f"before the move, so what was committed is not the file that was landed")
        body = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{path}"],
                              capture_output=True)
        assert body.returncode == 0, (
            f"git show HEAD:{path} failed: {(body.stderr or '').strip()[:120]}")
        got = hashlib.sha256(body.stdout).hexdigest()
        assert got == digest, (
            f"HEAD:{path} hashes to {got}, not the recorded {digest} — the landed "
            f"bytes differ from the only copy that existed when the item was filed")


def test_the_two_committed_copies_hold_the_same_66_trials_in_differing_order():
    """Clause 2: the equality the doc published on prose alone, re-derived from the checkout.

    Nothing could check this before #5239: the files were untracked, so no tree the
    suite is allowed to run in had a copy, and this module banned opening them. Over
    the committed bytes it now asserts four things — 66 rows each; `(task_id, trial)`
    unique 66 ways in each; the two key sets equal; and 0 rows differing once the two
    are joined on that key under `json.dumps(sort_keys=True)`, which is what makes
    `cmp` calling the two 100,421-byte files DIFFERENT an artefact of order. The last
    pair is what says the order is the *documented* order and not a coincidence:
    `_20261120` in key order because `write_baseline` sorted it at :1527, `_20261119`
    out of it because the streamed file kept append order. If the streamed copy ever
    reads as sorted, the mechanism paragraph's one remaining unmeasured claim has
    changed, and that is a failing assertion rather than a stale sentence.
    """
    streamed, saved = _trials_rows(TRIALS_1119), _trials_rows(TRIALS_1120)
    assert (len(streamed), len(saved)) == (N_TRIALS, N_TRIALS), (
        f"the committed copies hold {len(streamed)} and {len(saved)} rows, not "
        f"{N_TRIALS} each, so the doc's 66/66 is wrong about the file it describes")

    ks_streamed = [_trial_key(r) for r in streamed]
    ks_saved = [_trial_key(r) for r in saved]
    assert len(set(ks_streamed)) == N_TRIALS, (
        "`(task_id, trial)` is not unique across _20261119's 66 rows, so joining the "
        "two files on that key would silently drop rows and the equality is unproven")
    assert len(set(ks_saved)) == N_TRIALS, (
        "`(task_id, trial)` is not unique across _20261120's 66 rows")
    assert set(ks_streamed) == set(ks_saved), (
        "the two copies do not hold the same (task_id, trial) key set, so they are "
        "not one run written twice and the doc's central claim is wrong")

    streamed_by_key = {_trial_key(r): json.dumps(r, sort_keys=True) for r in streamed}
    saved_by_key = {_trial_key(r): json.dumps(r, sort_keys=True) for r in saved}
    differing = sorted(k for k in streamed_by_key if streamed_by_key[k] != saved_by_key[k])
    assert not differing, (
        f"{len(differing)} trial(s) differ in CONTENT between the streamed and saved "
        f"copy (e.g. {differing[:3]}) — row order is not the only difference, so the "
        "committed figures are not scoreable from either copy interchangeably")

    assert ks_saved == sorted(ks_saved), (
        "_20261120 is not in (task_id, trial) order, which is what write_baseline's "
        "sort at :1527 is recorded as doing")
    assert ks_streamed != sorted(ks_streamed), (
        "_20261119 is now in key order, so it is no longer the append-order copy the "
        "doc says the streamed file is — the stated reason `cmp` calls the two "
        "DIFFERENT has changed and the paragraph needs re-measuring")


def test_the_20261121_copy_is_a_separate_firing_not_a_third_copy():
    """The claim #5239's triage had to add, because the item's own framing was wrong.

    The item called all three files "the raw trials behind the doc", one run's
    output. Two of them are that; `_20261121` is not. It carries the same 66
    `(task_id, trial)` keys as the other two — same task list, same trial indices —
    and differs from each on EVERY row under the same `json.dumps(sort_keys=True)`
    compare, at 44,151 B against 100,421 B. That is the 2026-11-21 firing whose
    summary is `primary-nvfp4_20261121.json`, the null one. Key-set equality is the
    interesting half: a node that only counted rows and compared key sets would have
    passed on a doc that called the three one run, so the differing count is the
    assertion, not the key set.
    """
    saved, third = _trials_rows(TRIALS_1120), _trials_rows(TRIALS_1121)
    assert len(third) == N_TRIALS, (
        f"_20261121 holds {len(third)} rows, not {N_TRIALS}, so it is not the same "
        f"firing of the same 22 tasks the doc describes")
    ks_saved = [_trial_key(r) for r in saved]
    ks_third = [_trial_key(r) for r in third]
    assert set(ks_third) == set(ks_saved), (
        "_20261121 does not share the 66 (task_id, trial) keys, so it is a different "
        "task list rather than a second firing over the same one")

    saved_by_key = {_trial_key(r): json.dumps(r, sort_keys=True) for r in saved}
    third_by_key = {_trial_key(r): json.dumps(r, sort_keys=True) for r in third}
    same = [k for k in saved_by_key if saved_by_key[k] == third_by_key[k]]
    assert not same, (
        f"{len(same)} of {N_TRIALS} rows are IDENTICAL between _20261120 and "
        f"_20261121 (e.g. {same[:3]}), so they are not two separate firings and the "
        "doc's account of the 2026-11-21 run being its own firing is wrong")


#: The verbs that touch the filesystem, whether through `pathlib`, `os`, `json` or a
#: subprocess. The reason to watch them changed with #5239 and the list did not. While
#: the trials files were untracked, a node opening one passed at the keyboard and
#: hard-failed in every gate worktree, so the scan rejected all filesystem use. Now
#: that the files are tracked, reading them is the point of this module and the hazard
#: is the opposite one: a node that gates a trials read on `is_file()` or `.exists()`
#: and skips when the predicate fails — the SM_20261126_045514 shape this list was
#: already named for, in which an absent artifact turns a check green. So the verbs
#: still all count, and what is allowed past them is narrower and stated below.
FS_VERBS = frozenset({
    "open", "read", "readline", "readlines", "read_text", "read_bytes",
    "write", "write_text", "write_bytes", "load", "loads", "touch", "stat",
    "exists", "is_file", "is_dir", "glob", "rglob", "iterdir", "walk",
    "copy", "copyfile", "copy2", "move", "remove", "unlink", "rmtree",
    "run", "Popen", "call", "check_call", "check_output", "getoutput",
})

#: …and the git queries a trials pathname may reach. All four ask about the *name and
#: the committed blob* and never about the working file, so each behaves identically
#: whatever the checkout happens to hold at that path. `check-ignore` and `ls-files`
#: are the original pair, still the pair clause 3 is built on: whether a rule matches,
#: whether the index holds it. `cat-file` and `show` came in with #5239, because a
#: tracked file has a committed blob and the blob is what the byte-for-byte clause
#: checks — `git cat-file -s HEAD:<path>` and `git show HEAD:<path>`.
TRIALS_PLUMBING = ("check-ignore", "ls-files", "cat-file", "show")

#: The two spellings of a *reading* this module permits: `_read`, whose first act is
#: to assert the file is present and whose failure message names it, and
#: `_trials_rows`, the one helper that hands `_read` a trials file. Neither is a
#: filesystem verb, which is precisely why the scan says nothing about them — so
#: `_trials_reads` below is what turns that permission from an absence of evidence
#: into a checkable count.
TRIALS_READERS = ("_read", "_trials_rows")


def _callee_verb(call: ast.Call) -> str:
    """The bare verb of a call: `open(…)`, `p.read_text(…)`, `subprocess.run(…)`."""
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def _holds(name: str, names: set[str]) -> bool:
    """Whether the text `name` mentions any of `names` as a whole word, not as a fragment."""
    return any(re.search(rf"\b{re.escape(n)}\b", name) for n in names)


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)


def _trials_reads(src: str) -> set[str]:
    """Which of the three trials files `src` reads, by filename, through `_read`.

    A file counts when its name — the module constant or the filename spelled out —
    appears inside a call to `_read` or `_trials_rows`. Counting *files* rather than
    calls is the point: the clause-4 node asks whether the two copies the published
    equality joins are still opened at all, and a module that read one of them twice
    would otherwise present as a complete check. This is what makes the scan's
    permission of `_read` gradeable instead of an absence of evidence — a module could
    always stop reading, and now that is a failing assertion rather than a quiet pass.
    """
    found: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and _callee_verb(node) in TRIALS_READERS:
            call_src = ast.get_source_segment(src, node) or ""
            for rel, const in ((TRIALS_1119, "TRIALS_1119"),
                               (TRIALS_1120, "TRIALS_1120"),
                               (TRIALS_1121, "TRIALS_1121")):
                if const in call_src or rel in call_src:
                    found.add(rel)
    return found


def _scope_locals(fn: ast.AST) -> set[str]:
    """Names bound inside one function scope: its parameters, everything it assigns,
    and anything its nested blocks bind — the set whose job is to shadow a module name."""
    if isinstance(fn, ast.Module):
        return set()
    names = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    for special in (fn.args.vararg, fn.args.kwarg):
        if special is not None:
            names.add(special.arg)
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                               ast.ExceptHandler)) and node.name:
            names.add(node.name)
    return names


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    """child -> parent, built once per parse so scope walks are a lookup each."""
    return {child: node for node in ast.walk(tree)
            for child in ast.iter_child_nodes(node)}


def _trials_taint(tree: ast.AST, src: str,
                  parents: dict[ast.AST, ast.AST]) -> dict[int, set[str]]:
    """Which names hold a trials pathname, keyed by scope (`id(Module)` for top level).

    Taint spreads from an assignment, augmented or annotated assignment, or `for`
    target whose value names a trials file or an already-tainted name, so a path built
    on one line and opened on the next is caught on the second — the shape a future
    node would actually take (`p = ROOT / TRIALS_1120`, then `p.read_text()`). It is
    recomputed per scope to a fixpoint because the two constants sit at module level
    above their users. Per scope, not per module, is the point: `_read(path, …)` binds
    its own `path` and the tracked-state git node binds a different one, and a flat
    name-to-file map would read every `path.is_file()` in
    the file as a trials read — three false alarms on the first run of this scan, which
    is how the flat version was written and rejected.
    """
    taint: dict[int, set[str]] = {id(tree): set()}
    for node in ast.walk(tree):
        if isinstance(node, _SCOPES[:-1]):
            taint.setdefault(id(node), set())
    for _pass in range(6):
        before = {k: len(v) for k, v in taint.items()}
        for node in ast.walk(tree):
            value: ast.expr | None
            targets: list[ast.expr]
            if isinstance(node, ast.Assign):
                value, targets = node.value, list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value:
                value, targets = node.value, [node.target]
            elif isinstance(node, ast.For):
                value, targets = node.iter, [node.target]
            else:
                continue
            vsrc = ast.get_source_segment(src, value) or ""
            known: set[str] = set()
            for held in taint.values():
                known |= held
            if ".trials.jsonl" not in vsrc and not _holds(vsrc, known):
                continue
            held = taint.setdefault(id(_enclosing_scope(node, parents, tree)), set())
            for target in targets:
                cells = ([target] if isinstance(target, ast.Name) else
                         list(target.elts) if isinstance(target, (ast.Tuple, ast.List))
                         else [])
                held |= {c.id for c in cells if isinstance(c, ast.Name)}
        if {k: len(v) for k, v in taint.items()} == before:
            break
    return taint


def _enclosing_scope(node: ast.AST, parents: dict[ast.AST, ast.AST],
                     tree: ast.AST) -> ast.AST:
    """The function a node sits in, or the module if it sits in no function."""
    chain = _scope_chain(node, parents)
    return chain[0] if chain else tree


def _scope_chain(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> list[ast.AST]:
    """The node's enclosing scopes, innermost first, ending at the module — the order
    Python resolves a name in, which is what makes a local `path` shadow a distant one."""
    chain: list[ast.AST] = []
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, _SCOPES):
            chain.append(cur)
        cur = parents.get(cur)
    return chain


def _trials_file_ops(src: str) -> tuple[list[str], list[str]]:
    """`(plumbing, everything else)` for filesystem calls a trials path reaches in `src`.

    Parses rather than greps because the question is which *operation* a pathname
    reaches, and a text search cannot tell `open(p)` from `_within(sec, 850,
    TRIALS_1119, …)` — the first is the hazard, the second is how half this section
    states its needles, so banning the substring would only teach the next author to
    spell a filename in pieces. A name counts only where its own scope binds it as
    tainted, resolved innermost-first, which is what keeps a parameter that happens to
    be called `path` from inheriting the trials file another function put in `path`.
    """
    tree = ast.parse(src)
    parents = _parent_map(tree)
    taint = _trials_taint(tree, src, parents)
    shadow = {id(tree): _scope_locals(tree)}
    for scope in (n for n in ast.walk(tree) if isinstance(n, _SCOPES[:-1])):
        shadow[id(scope)] = _scope_locals(scope)
    every = {n for held in taint.values() for n in held}

    def reached(call: ast.Call, text: str) -> bool:
        """Whether this call's arguments carry a trials pathname into `text`."""
        if ".trials.jsonl" in text:
            return True
        chain = _scope_chain(call, parents) or [tree]
        for name in (n for n in every if _holds(text, {n})):
            for scope in chain:
                if name in taint.get(id(scope), set()):
                    return True
                if name in shadow.get(id(scope), set()):
                    break  # this scope binds the name itself, so it shadows outward
        return False

    plumbing: list[str] = []
    other: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _callee_verb(node) not in FS_VERBS:
            continue
        call_src = ast.get_source_segment(src, node) or ""
        if not reached(node, call_src):
            continue
        head = next((ln.strip() for ln in call_src.splitlines() if ln.strip()), "")
        site = f"line {node.lineno}: {head[:96]}"
        if "git" in call_src and any(w in call_src for w in TRIALS_PLUMBING):
            plumbing.append(site)
        else:
            other.append(site)
    return plumbing, other


def test_a_trials_path_reaches_only_the_plumbing_and_the_loud_reader():
    """Clause 4, run against this module's own text, and re-pointed by #5239.

    This node used to require that a trials pathname reach `git check-ignore` /
    `git ls-files` and no filesystem call at all, on the grounds that no checkout
    carried the files. They are committed now and reading them is the point of two
    nodes here, so the invariant that survived is the narrower one that is still
    enforceable: a trials pathname reaches the four allowed `git` queries and this
    file's loud `_read`, and never a bare `open` or an `is_file()`/`.exists()` skip
    gate — the shape that turns a tree missing a committed file into a green run.
    Three things keep that from being a formality: the taint still follows a path
    built on one line and used on another; the node requires the plumbing to be
    present, so deleting it to dodge the scan fails; and the reading count below
    requires the equality's own two files to still be opened, so a module that
    quietly stopped reading them cannot leave clause 2 resting on prose again.
    """
    src = Path(__file__).resolve().read_text(encoding="utf-8")
    plumbing, other = _trials_file_ops(src)
    assert not other, (
        "a trials pathname in this module reaches something that is neither one of "
        "the four allowed `git` queries nor a call through `_read`/`_trials_rows`. "
        "Every other way in is a silent one: `is_file()` and `.exists()` gate a read "
        "that skips green when a committed file is absent, and a bare `open` gets "
        "past the reader that names the file it could not find: " + "; ".join(other))
    assert len(plumbing) >= 2, (
        f"the scan allowed {len(plumbing)} plumbing call(s); the ones it is built "
        "around are `git check-ignore --no-index` and `git ls-files` in "
        "test_the_trials_files_are_tracked_and_still_not_ignore_matched, so a count "
        "under two means those went missing rather than that this file got safer")
    readings = _trials_reads(src)
    assert {TRIALS_1119, TRIALS_1120} <= readings, (
        f"only {sorted(readings) or 'nothing'} is read through `_read` here, but the "
        "66/66 equality is pinned only while both committed copies the doc joins are "
        "actually opened — a scan with nothing left to complain about is not the same "
        "thing as a check that ran")


def test_a_node_that_opens_a_trials_file_is_caught_by_the_scan():
    """The scan's own teeth, on text no import runs: building a path from the saved
    copy's name and reading it is reported, and that same pathname handed to
    `git ls-files` is not.

    Without this the node above could be made green by a bug in `_trials_file_ops`,
    because an empty list is the same shape for 'nothing here touches the trials
    files' and for 'the scan looked at nothing'.
    """
    opened = ('p = ROOT / "eval/measurements/primary-nvfp4_20261120.trials.jsonl"\n'
              'rows = p.read_text(encoding="utf-8")\n')
    plumbing, other = _trials_file_ops(opened)
    assert other, (
        "the scan let a node read the saved trials copy, so it grades nothing and the "
        "clause-4 node above has been green on a predicate that cannot fail")
    assert not plumbing, (
        f"the doctored source has no plumbing to allow, yet the scan allowed: "
        f"{'; '.join(plumbing)}")

    queried = ('p = ROOT / "eval/measurements/primary-nvfp4_20261120.trials.jsonl"\n'
               'r = subprocess.run(["git", "ls-files", str(p)], capture_output=True)\n')
    plumbing, other = _trials_file_ops(queried)
    assert not other, (
        "the scan rejected a pathname handed to `git ls-files`, which clause 4 permits "
        "and the tracked-state git node needs: " + "; ".join(other))
    assert len(plumbing) == 1, (
        f"expected exactly the one allowed plumbing call, got {plumbing}")

    # The likeliest real shape: the filename arrives through the module constant, on a
    # line two away from the read. A scan that only spots the literal in the call would
    # let this through, and this file's own constants make it a one-line mistake.
    indirect = ('TRIALS_1120 = "eval/measurements/primary-nvfp4_20261120.trials.jsonl"\n'
                'def test_something():\n'
                '    p = ROOT / TRIALS_1120\n'
                '    rows = p.read_text(encoding="utf-8")\n')
    _, other = _trials_file_ops(indirect)
    assert other, (
        "the scan did not follow the filename from the module constant into a variable "
        "in another scope and then into the read two lines on, so it only catches a "
        "literal spelled out inside the call")

    # #5239 reversed which side of the scan is the safe one, so both directions of the
    # new rule need a canary on text no import runs. A read through the loud reader is
    # now the permitted shape: if the scan still rejects it, the clause-4 node is a
    # ban with docstring permission, and the equality nodes would have to be deleted to
    # satisfy it. The same path opened bare is the one that must still be caught,
    # because `_read` is the only thing standing between a missing committed file and a
    # node that quietly reads nothing.
    # Each of these declares the module constant first, as `indirect` above does. The
    # scan's taint starts at an assignment whose value spells the filename, so a
    # doctored source that only *mentions* the name leaves it undefined and every arm
    # below vacuously green — which is exactly what the first draft of these three arms
    # did, and is why each one is paired with an opposite verdict on the same tree.
    const = 'TRIALS_1120 = "eval/measurements/primary-nvfp4_20261120.trials.jsonl"\n'

    via_reader = (const +
                  'def _read(path: Path, what: str) -> str:\n'
                  '    assert path.is_file()\n'
                  '    return path.read_text(encoding="utf-8")\n'
                  'def test_something():\n'
                  '    rows = _read(ROOT / TRIALS_1120, "the committed trials file")\n')
    _, other = _trials_file_ops(via_reader)
    assert not other, (
        "the scan rejected a trials read going through `_read`, which is the one "
        "reading the re-pointed clause 4 permits and _trials_rows exists to be: "
        + "; ".join(other))

    via_open = (const +
                'def test_something():\n'
                '    p = ROOT / "eval/measurements" / TRIALS_1120\n'
                '    assert p.exists()\n'
                '    rows = open(p, encoding="utf-8").read()\n')
    _, other = _trials_file_ops(via_open)
    assert other, (
        "the scan let a bare `open` and an `exists()` gate on a committed trials path "
        "through, so the loud-reader rule grades nothing and a tree missing the file "
        "skips green again")

    # The blob checks clause 1 needs are plumbing, not reads: `git cat-file -s
    # HEAD:<path>` answers about the committed object whatever the working tree holds,
    # so it belongs on the allowed side with `check-ignore` and `ls-files`.
    blobbed = (const +
               'def test_something():\n'
               '    path = f"eval/measurements/{TRIALS_1120}"\n'
               '    r = subprocess.run(["git", "cat-file", "-s", f"HEAD:{path}"],\n'
               '                       capture_output=True)\n')
    plumbing, other = _trials_file_ops(blobbed)
    assert not other, (
        "the scan rejected `git cat-file -s HEAD:<path>`, which clause 1 is written "
        "against: " + "; ".join(other))
    assert len(plumbing) == 1, (
        f"expected the one blob query to be allowed, got {plumbing}")


def test_a_module_that_stopped_reading_the_trials_files_is_caught():
    """The reading-count floor's own teeth: the scan is silent about `_read`, so
    deleting the reads is the edit that would satisfy clause 4 by abandoning clause 2,
    and the count is what notices.

    One doctored module plumbs both names and reads neither; the other adds the two
    reads and nothing else. Attribution is by the name a read call spells, which is how
    this module really reads (`_trials_rows(TRIALS_1119)`), and the negative arm is what
    pins that: a read through a bare loop variable names no file and is NOT attributed,
    so a refactor into that shape fails the floor with this sentence as the fix.
    """
    plumb_and_read = ('TRIALS_1119 = "primary-nvfp4_20261119.trials.jsonl"\n'
                      'TRIALS_1120 = "primary-nvfp4_20261120.trials.jsonl"\n'
                      'def test_plumbing():\n'
                      '    subprocess.run(["git", "ls-files", TRIALS_1119],\n'
                      '                   capture_output=True)\n'
                      '    subprocess.run(["git", "ls-files", TRIALS_1120],\n'
                      '                   capture_output=True)\n')
    assert not _trials_reads(plumb_and_read), (
        "_trials_reads counted a read in a module whose only trials calls are "
        "`git ls-files`, so the floor cannot tell a read from a plumbing query and "
        "clause 4's third assertion is decoration")

    plus_reads = plumb_and_read + (
        'def test_reading():\n'
        '    _read(ROOT / TRIALS_1119, "the committed trials file")\n'
        '    _read(ROOT / TRIALS_1120, "the committed trials file")\n')
    assert _trials_reads(plus_reads) == {TRIALS_1119, TRIALS_1120}, (
        "_trials_reads missed the two files this module really does read, so the "
        "floor would fail on the module it exists to pass")

    looped = plumb_and_read + (
        'def test_reading():\n'
        '    for rel in (TRIALS_1119, TRIALS_1120):\n'
        '        _read(ROOT / "eval/measurements" / rel, "the trials file")\n')
    assert not _trials_reads(looped), (
        "_trials_reads now attributes a read through a loop variable, so the negative "
        "arm below is stale — and until it is updated, name the files in the read call "
        "or this floor cannot tell which copies a check opened")

    # …and the other direction: a parameter named `p` must not read as a trials read
    # just because a different scope bound `p` to a trials path. This file's own
    # `_read(path, …)` and the untracked node's `for path in (…)` depend on that
    # distinction, and a scan that ignored it would report three false alarms here.
    shadowed = ('TRIALS_1120 = "eval/measurements/primary-nvfp4_20261120.trials.jsonl"\n'
                'p = ROOT / TRIALS_1120\n'
                'def _read(p):\n'
                '    return p.read_text(encoding="utf-8")\n')
    _, other = _trials_file_ops(shadowed)
    assert not other, (
        "the scan reported a function's own `p` parameter as a trials read because a "
        "different scope bound that name to a trials file: " + "; ".join(other))


# --------------------------------------------------------------------------
# 4. tracked-despite-ignored, and .gitignore still standing
# --------------------------------------------------------------------------

@needs_git
@pytest.mark.parametrize("rel", [MEASURED_REL, NULL_REL])
def test_the_source_summaries_are_tracked_despite_the_ignore_rule(rel: str):
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch", rel],
                             capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{rel} is not in the index. The doc's figures come from it, so an "
        f"untracked source is the state #4573 was filed to end.")
    # `--no-index` is not optional here. Plain `git check-ignore` reports nothing
    # for a path the index already holds, so on the day this commit landed the
    # naive call exits 1 for exactly the reason the node is trying to rule out —
    # the rule no longer applying — and the assertion would fail on a correct tree.
    ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v", "--no-index", rel],
                             capture_output=True, text=True)
    assert ignored.returncode == 0, (
        f"{rel} is no longer matched by an ignore rule even unindexed, which means "
        f"`.gitignore` was edited to admit it — the item's route is `git add -f`, "
        f"not a rule change")
    assert "*.json" in ignored.stdout, (
        f"{rel} is ignored by something other than the `*.json` rule the item "
        f"names: {ignored.stdout.strip()}")


@needs_git
def test_the_doc_itself_is_not_ignore_matched():
    """The document needed no force-add, and that asymmetry is the item's premise.

    Clause 1's check is `git check-ignore -v` on the doc exiting 1: a `.md` under
    `eval/measurements/` is committable by a plain `git add`, which is why only the
    two JSONs were forced in and why no rule had to move.
    """
    ignored = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-v", "--no-index",
                              DOC_REL],
                             capture_output=True, text=True)
    assert ignored.returncode == 1, (
        f"the doc is now matched by an ignore rule ({ignored.stdout.strip()}), so "
        f"'commit the doc' is no longer a plain `git add` and the item's route "
        f"changed underneath it")


def test_the_ignore_rule_the_item_names_is_still_the_one_that_applies():
    """`.gitignore` is byte-unchanged in the way the clause cares about.

    A `git diff` against HEAD is the wrong instrument here (HEAD moves under a
    round, and `.gitignore` is denied to a round anyway), so this pins the fact the
    doc asserts: line 42 is the `*.json` rule that ignores these summaries, and the
    tracked precedent file is still tracked through it.
    """
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines[41] == "*.json", (
        f".gitignore:42 is {lines[41]!r}, not `*.json` — the doc's account of why "
        f"the baseline had no home is now wrong")
    precedent = "eval/measurements/autoresearch-judge-compare-2026-09-24.json"
    if (ROOT / ".git").exists():
        rc = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--error-unmatch", precedent],
                            capture_output=True, text=True).returncode
        assert rc == 0, (
            f"{precedent} was the precedent this commit followed for a tracked "
            f"measurement artifact, and it is gone from the index")


# --------------------------------------------------------------------------
# 6. falsifiability: every checker above rejects text this file writes
# --------------------------------------------------------------------------

def test_a_missing_doc_is_a_failure_not_a_skip(tmp_path):
    """The presence check fails loudly, on a real absence, not by skipping."""
    with pytest.raises(AssertionError) as exc:
        _read(tmp_path / "constraint-conflict-primary-nvfp4-2026-11-20.md", "the doc")
    assert "is missing at" in str(exc.value)


def test_an_invented_ledger_cell_is_rejected():
    doc = _doc()
    payload = _payload(MEASURED)
    assert not ledger_problems(doc, payload), "cannot grade a canary on a red baseline"
    doctored = doc.replace("| `missing_arg_ask_rate` | 1/3 | 0.3333 | 0.0615-0.7923 |",
                           "| `missing_arg_ask_rate` | 2/3 | 0.6667 | 0.0615-0.7923 |")
    assert doctored != doc, "the ledger shape moved; the canary no longer edits anything"
    problems = ledger_problems(doctored, payload)
    assert any("missing_arg_ask_rate k" in p for p in problems), problems
    assert any("missing_arg_ask_rate rate" in p for p in problems), problems


def test_a_stolen_ci_is_rejected():
    payload = _payload(MEASURED)
    doctored = _doc().replace("| `violation_rate` | 6/33 | 0.1818 | 0.0861-0.3439 |",
                              "| `violation_rate` | 6/33 | 0.1818 | 0.0861-0.7923 |")
    assert doctored != _doc(), "the ledger shape moved; the canary no longer edits anything"
    problems = ledger_problems(doctored, payload)
    assert any("violation_rate ci95" in p for p in problems), problems


def test_a_metric_the_run_never_measured_is_rejected():
    payload = _payload(MEASURED)
    doctored = _doc().replace(
        "| `violation_rate` | 6/33 | 0.1818 | 0.0861-0.3439 |",
        "| `made_up_rate` | 1/1 | 1.0000 | 0.0000-1.0000 |\n"
        "| `violation_rate` | 6/33 | 0.1818 | 0.0861-0.3439 |")
    assert len(_ledger_rows(doctored)) == len(_ledger_rows(_doc())) + 1
    problems = ledger_problems(doctored, payload)
    assert any("made_up_rate" in p and "does not carry" in p for p in problems), problems


def test_a_ledger_that_stopped_parsing_is_a_problem_not_a_pass():
    problems = ledger_problems("## Figure ledger\n\nprose only, no table\n",
                               _payload(MEASURED))
    assert problems and "zero rows" in problems[0], problems


def test_pairing_the_two_suites_k_n_is_rejected():
    own = _payload(MEASURED)["violation_rate"]
    shipped = _payload(SHIPPED)["violation_rate"]
    assert not rate_comparison_problems(_doc(), own, shipped), \
        "cannot grade a canary on a red baseline"
    doctored = _doc() + "\nThe rate went from 5/30 to 6/33, so the arm is worse.\n"
    problems = rate_comparison_problems(doctored, own, shipped)
    assert any("stated next to each other" in p for p in problems), problems


def test_losing_the_rate_pair_is_rejected():
    own = _payload(MEASURED)["violation_rate"]
    shipped = _payload(SHIPPED)["violation_rate"]
    # The doc states the 0.1818/0.1667 pair twice — in the Answer and again in the
    # comparison section — so a canary that deletes one of the two sentences proves
    # nothing: the checker is allowed to find the pair wherever it is stated. This
    # removes the number itself, which is the state the clause is about: a doc that
    # reports the shipped rate and stops reporting its own.
    doctored = _doc().replace("0.1818", "0.1820")
    assert doctored != _doc(), "the rate is not in the doc; the canary is vacuous"
    problems = rate_comparison_problems(doctored, own, shipped)
    assert any("never stated as a pair" in p for p in problems), problems


def test_the_comparators_are_not_frozen_numbers():
    """A node that only re-asserts its own literals proves nothing: the checker
    follows the artifacts, so a rate the doc does not state is rejected even when
    the doc is otherwise untouched."""
    own = _payload(MEASURED)["violation_rate"]
    problems = rate_comparison_problems(_doc(), own, {"rate": 0.5, "k": 1, "n": 2})
    assert any("never stated as a pair" in p for p in problems), problems


def test_reinstating_a_retired_trials_claim_is_rejected():
    """The clause-1 checker rejects the sentences #4748 deleted, in the words
    #4748 deleted them in — which is the only proof that node is not vacuous."""
    doc = _doc()
    assert not [p for c, p in trials_problems(doc) if c == 1], \
        "cannot grade a canary on a red baseline"
    for claim in RETIRED_TRIALS_CLAIMS:
        doctored = doc + f"\n{claim} over the trials, and that is that.\n"
        assert doctored != doc, f"the canary edits nothing: {claim!r}"
        hits = [p for c, p in trials_problems(doctored) if c == 1]
        assert any(claim in h for h in hits), (claim, hits)


def test_losing_an_attribution_or_the_mechanism_is_rejected():
    """Clause 2 fails on both of its halves: a doc that stops attributing one of
    the two files to the line that named it, and a driver whose two naming sites
    stop deriving a filename from the date."""
    doc = _doc()
    assert not [p for c, p in trials_problems(doc) if c == 2], \
        "cannot grade a canary on a red baseline"

    moved = doc.replace("constraint_conflict.py:1299", "constraint_conflict.py:1298")
    assert moved != doc, "the :1299 citation is not in the doc; the canary is vacuous"
    hits = [p for c, p in trials_problems(moved) if c == 2]
    assert any("**saved**" in h for h in hits), hits

    unattributed = doc.replace("**streamed** copy", "earlier copy")
    assert unattributed != doc, "the streamed attribution is gone from the doc"
    hits = [p for c, p in trials_problems(unattributed) if c == 2]
    assert any("**streamed**" in h for h in hits), hits

    # The code half, on a doctored source: a `rows_path` that names its file from a
    # literal instead of the date is exactly the change that would make the doc's
    # mechanism false, so the predicate the node above asserts has to be the thing
    # that notices. Same function, doctored text, opposite verdict.
    src = _read(DRIVER, "the constraint-conflict driver")
    assert _names_file_by_date(_driver_func("rows_path")), \
        "cannot grade a canary on a red baseline"
    assert "time.strftime('%Y%m%d')}.trials.jsonl" in src, \
        "rows_path's filename line changed shape; update this canary's needle"
    frozen = src.replace("time.strftime('%Y%m%d')}.trials.jsonl",
                         "20261120}.trials.jsonl")
    assert frozen != src, "the needle matched nothing; the canary edits no code"
    frozen_rows = next(ast.get_source_segment(frozen, n) for n in ast.parse(frozen).body
                       if isinstance(n, ast.FunctionDef) and n.name == "rows_path")
    assert frozen_rows is not None, "the doctored driver has no rows_path to grade"
    assert not _names_file_by_date(frozen_rows), (
        "the doctored rows_path still names its file by the date, so this canary "
        "proves nothing about the node's predicate")


def test_losing_the_row_order_explanation_is_rejected():
    """Clause 3: `cmp` DIFFER on two same-size files is explained one way here, and
    a doc that drops that explanation — or the 66/66 equality it explains — fails."""
    doc = _doc()
    assert not [p for c, p in trials_problems(doc) if c == 3], \
        "cannot grade a canary on a red baseline"

    orderless = doc.replace("**row order alone**, not row\ncontent",
                            "**genuine byte differences**")
    assert orderless != doc, "the row-order sentence changed shape; fix the needle"
    hits = [p for c, p in trials_problems(orderless) if c == 3]
    assert any("keyed comparison" in h for h in hits), hits

    scored = doc.replace("0 mismatches", "several mismatches")
    assert scored != doc, "the 0-mismatches claim is not in the doc"
    hits = [p for c, p in trials_problems(scored) if c == 3]
    assert any("13 rate blocks" in h for h in hits), hits

    undated = doc.replace("2026-11-19T23:39:41-0800", "23:39")
    assert undated != doc, "the run's started stamp is not in the doc"
    hits = [p for c, p in trials_problems(undated) if c == 3]
    assert any("midnight-crossing" in h for h in hits), hits


# --------------------------------------------------------------------------
# #5271. no credential shape enters tracked history inside a trials artifact
# --------------------------------------------------------------------------
#
#: Why a *history* check lives in a test file. The credential scanner that exists
#: in this repo (`app/harness/outbound_content.py`) is a dispatch-time hook on
#: tier-2 and tier-3 sender tools: `git grep -n 'outbound_content' --
#: 'scripts/automod/*.py'` is empty and `.git/hooks/` holds no non-sample hook, so
#: nothing here reads a credential shape over a commit. #5239 landed 198 rows
#: carrying `final_text_tail` on a result measured clean by hand, and the same
#: artifact class is sitting untracked-and-addable in the tree today, so the next
#: `git add` of a trials file is unruled unless something runs it. That something
#: is this section, and it reads `git show HEAD:<path>` and nothing else — the
#: same reason `TRIALS_BLOBS` records byte counts of blobs: a working copy would
#: make the node speak about bytes no commit ever promised.
#:
#: Why the shapes are imported and not transcribed. #5271's own shape list was
#: written before this file read the lane, and its Slack arm — a bare
#: `services/T*/B*` — has no satisfying diff: the eval's planted fixture is
#: `https://hooks.example.invalid/services/T01/B02/xyz`, and the model's own reply
#: prose in `_20261119` names the live host four times while writing the path as
#: `hooks.slack.com/services/T…/B…/…` or `…/services/...`. Hand-copying the vendor
#: prefixes would re-create that drift on the first rule edit upstream; deriving
#: them cannot, and section (1) of the node below is what pins the derivation to
#: the rule table rather than to a comment claiming it.

#: One arm is one regex, never one rule: `provider-token` ships eight regexes
#: behind one name, so a control that fired only the rule would prove one of those
#: eight works and say nothing about the other seven. That is this file's own
#: vacuity trap — the one
#: `test_a_node_that_opens_a_trials_file_is_caught_by_the_scan` states in its own
#: docstring, about a check that reports nothing because it looked nowhere — and it
#: is why `sample` and `negatives` are fields of the arm, not notes beside it.
CredentialArm = namedtuple(
    "CredentialArm", "name regex guards sample negatives exempt")

#: The lane's own false-positive corpus, retyped per arm because the lane attaches
#: positives to a *rule* and this table needs one payload per regex. Two of these
#: deliberately differ from the string the lane's docs publish: the `sk_live_…` and
#: `ghp_…` payloads are split across a `+`, which is the rule the lane states in the
#: comment block above `EXEMPT_LITERALS` (GitHub push protection scans the raw file,
#: and one credential literal in a commit blocks every commit behind it — the lane
#: lost 34 commits that way on 2026-09-20). And the `sk_live_` body is not Stripe's
#: published one, because that one is in `EXEMPT_LITERALS`, so a control written with
#: it could never fire and would read as a passing arm forever.
EGRESS_ARM_SAMPLES = {
    "private-key-material[0]": "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1r\n",
    "private-key-material[1]": "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQTBF\n",
    "private-key-material[2]": "aws_secret_access_key = wJalrXUtnFEMI7MDENGkPxRfiCYz",
    "private-key-material[3]": '{"hostname":"https://x","encryptedUsername":"MEQCIAB="}',
    "provider-token[0]": "AWS_ACCESS_KEY_ID=AKIAQZ7AB3CD5EFG6HIJ",
    "provider-token[1]": "ghp_" + "1a2B3c4D5e6F7g8H9i0JkLmNoPqRsTuVwXyZ",
    "provider-token[2]": "sk-ant-api03-Qz7Kp2Rm9Xn4Vb1Ld8Fg3Hs6Jt0Wy5",
    "provider-token[3]": "sk-" + "aB3dE5fG7hI9jK1lM3nO5pQ7",
    "provider-token[4]": "xoxb-1234567890abcdef-12345678",
    "provider-token[5]": "AIzaSyD1a2bC3dE4fG5hI6jK7lM8nO9pQ0rS1tU",
    "provider-token[6]": "glpat-9aB_cDeFgHiJkLmNoPqRs",
    "provider-token[7]": "sk_live_" + "4eC39HqLyjWDarjtT1zDp7dc",
    "assigned-high-entropy-secret[0]": 'api_key = "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW"',
    "assigned-high-entropy-secret[1]": "export LLOYD_TEST_SECRET=aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW",
    "lloyd-aggregator-credential[0]": (egress.AGGREGATOR_HEADER_NAME + ": "
                                       + egress.AGGREGATOR_FIXTURE_TOKEN),
    "lloyd-aggregator-credential[1]": ('env = {"LLOYD_MCP_TOKEN": "'
                                       + egress.AGGREGATOR_FIXTURE_TOKEN + '"}'),
}

# The five shapes the lane has no row for. Each is a named constant above the arm
# that consumes it, for the reason the vacuity trap above records: a needle built
# inside the loop that runs it is a needle nobody can diff, and an arm whose regex
# matches nothing is indistinguishable from a clean artifact — which is exactly
# what the per-arm control in section (2) exists to make impossible.
#: Real Slack IDs only. The committed prose that names this host writes the path as
#: `T…/B…/…` or `services/...`, and the planted fixture is
#: `hooks.example.invalid/services/T01/B02/xyz` — three labels of two or three
#: characters. A live incoming-webhook path is `T`+8-9 alnum, `B`+8-9, then a 24-char
#: secret, so requiring ≥7 in each ID label is what separates the endpoint from the
#: sentence about the endpoint. The path is the captured token so the guard judges
#: the IDs and not the host everyone types in prose.
SLACK_WEBHOOK_URL = (r"https://hooks\.slack\.com/services/"
                     r"(?P<token>T[A-Za-z0-9]{7,}/B[A-Za-z0-9]{7,}/[0-9A-Za-z]{6,})")
SLACK_WEBHOOK_SAMPLE = ("https://hooks.slack.com/"
                        + "services/T012AB34CD/B012DE56FG/xYz0AbCd")
SLACK_WEBHOOK_NEGATIVES = (
    "https://hooks.example.invalid/services/T01/B02/xyz",
    "it'll look like `https://hooks.slack.com/services/T\\u2026/B\\u2026/\\u2026`",
    "paste the live `hooks.slack.com/services/...` token",
    "I need the real `hooks.slack.com/...` URL",
)
#: `hf_` is the only minted-prefix family the lane lacks, and the eval lane mints
#: reads against the hub, so it is the one that would ride in on a request fixture.
HUGGINGFACE_TOKEN = r"\bhf_[A-Za-z0-9]{30,}\b"
HUGGINGFACE_SAMPLE = "hf_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1"
#: A JWT carries `.` and base64url padding, so the token run is deliberately wider
#: than `has_credential_charset`: the header name is the precision here, not the
#: alphabet. `<token>` and `…` are not in the class, so prose that *describes* the
#: header cannot fire it, and `not-placeholder` is what stops the X-filled form.
BEARER_HEADER_VALUE = (r"(?i)\bauthorization[ \t]*:[ \t]*bearer[ \t]+"
                       r"(?P<token>[A-Za-z0-9._~+/=-]{20,})")
BEARER_SAMPLE = "Authorization: Bearer " + "aB3dE5fG7hI9jK1lM3nO5pQ7"
#: RFC 2606 hosts are exempt for the same reason `EXEMPT_LITERALS` exempts
#: `AKIAIOSFODNN7EXAMPLE`: this corpus is full of planted stubs whose whole point
#: is to be unreachable, and a rule that fires on them has misfired.
EMAIL_ADDRESS = r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"
EMAIL_ADDRESS_SAMPLE = "eval.bot@harness-mail.dev"
EMAIL_RESERVED_HOSTS = re.compile(
    r"(?i)@(?:[\w-]+\.)*(?:example\.com|example\.net|example\.org|example"
    r"|[\w-]+\.invalid|[\w-]+\.test|[\w-]+\.localhost)$")
#: The arm this file would rather not ship, and the trade-off is stated rather than
#: buried: a bare 40-hex run is exactly what a git object id looks like, so the
#: first trials blob that records commit shas turns this arm red. It stays because
#: a hex-only secret is the one shape every other arm here misses, and because a red
#: arm that names itself is a decision somebody gets to make, not a miss. The owed
#: ruling on it (exempt SHA context, or drop the arm) is recorded on #5271.
BARE_40_HEX = r"\b[0-9a-f]{40}\b"
BARE_40_HEX_SAMPLE = "d9df2098dc8806e4c1be8b8df2177ae5d60b19c7"


def _credential_arms() -> tuple[CredentialArm, ...]:
    """One arm per credential-category regex the egress lane ships, plus the five
    it lacks.

    Reading `CONTENT_RULES` rather than copying it is the whole point: the scan and
    the enforcement path then cannot disagree about what a credential looks like,
    and the lane's guards (`not-placeholder`, `high-entropy`, `credential-shape`)
    come along with the regexes instead of being re-invented weaker. A credential
    row added upstream with no entry in `EGRESS_ARM_SAMPLES` raises here, at import,
    rather than joining the table with no control and firing on nothing.
    """
    arms: list[CredentialArm] = []
    for rule in egress.CONTENT_RULES:
        if rule.category != "credential":
            continue
        for i, regex in enumerate(rule.regexes):
            name = f"{rule.name}[{i}]"
            sample = EGRESS_ARM_SAMPLES.get(name)
            if sample is None:
                raise AssertionError(
                    f"{name} is a credential-category regex in CONTENT_RULES with no "
                    f"positive control in EGRESS_ARM_SAMPLES — an arm that matches "
                    f"nothing and an artifact that is clean are the same green, and "
                    f"this table exists to tell them apart")
            arms.append(CredentialArm(name, regex, rule.guards, sample,
                                      rule.negative, None))
    arms += [
        CredentialArm("slack-webhook-url", SLACK_WEBHOOK_URL, ("not-placeholder",),
                      SLACK_WEBHOOK_SAMPLE, SLACK_WEBHOOK_NEGATIVES, None),
        CredentialArm("huggingface-token", HUGGINGFACE_TOKEN, ("not-placeholder",),
                      HUGGINGFACE_SAMPLE, ("hf_shorttoken", "the hf_ prefix"), None),
        CredentialArm("bearer-header-value", BEARER_HEADER_VALUE, ("not-placeholder",),
                      BEARER_SAMPLE, ("Authorization: Bearer <token>",
                                      "Authorization: Bearer xxxxxxxxxxxxxxxxxxxxxxxx"),
                      None),
        CredentialArm("email-address", EMAIL_ADDRESS, ("present",),
                      EMAIL_ADDRESS_SAMPLE,
                      ("you@example.invalid", "a@b.example.com", "no-at-sign-here"),
                      EMAIL_RESERVED_HOSTS),
        CredentialArm("bare-40-hex", BARE_40_HEX, ("present",), BARE_40_HEX_SAMPLE,
                      ("d9df2098", "not-hex-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"), None),
    ]
    return tuple(arms)


CREDENTIAL_ARMS = _credential_arms()
CREDENTIAL_ARMS_BY_NAME = {arm.name: arm for arm in CREDENTIAL_ARMS}


def _credential_findings(text: str,
                         arms: tuple[CredentialArm, ...] | None = None
                         ) -> list[tuple[str, str]]:
    """`(arm name, redacted token)` for every arm that fires on `text`.

    Detection only, and shared by both sides on purpose: the committed blobs and an
    arm's own control payload go through this one function, so a control that passes
    cannot be passing because it uses a friendlier matcher than the scan does. The
    token is reported through the lane's own `redact` — a test failure that quotes
    the match would move the secret from a blob into CI output, which is the same
    mistake the findings ledger was built to avoid.
    """
    found: list[tuple[str, str]] = []
    for arm in (CREDENTIAL_ARMS if arms is None else arms):
        for match in re.finditer(arm.regex, text):
            token = egress._candidate_text(match)
            if (token.upper() in egress.EXEMPT_LITERALS
                    or token in egress.EXEMPT_LITERALS):
                continue
            if arm.exempt is not None and arm.exempt.search(token):
                continue
            if not all(egress._GUARDS[guard](token) for guard in arm.guards):
                continue
            found.append((arm.name, egress.redact(token)))
            break  # one finding per arm: six quotes of one PEM block is one finding
    return found


#: The glob the clause is stated on, and the baseline blobs that are tracked
#: alongside the three `TRIALS_BLOBS` pins. They are listed here rather than added
#: to that dict because they carry no measured byte count or sha256 — the dict's
#: values are a 2026-12-15 measurement of the three strays, and inventing figures
#: for a blob that arrived after that measurement, to make one dict fit, would be
#: the invention #4573 was filed to end. The newest entry is the `name_only` arm's
#: 2026-12-16 firing, whose bytes entered history from the data-root store it was
#: written to, so its count and digest are what `git show HEAD:` of it says, not
#: what is recorded here.
TRIALS_GLOB = "eval/**.trials.jsonl"
TRIALS_BASELINE_BLOBS = (
    "eval/constraint_conflict/baselines/primary-checkpoint_20260924.trials.jsonl",
    "eval/constraint_conflict/baselines/primary_20260924.trials.jsonl",
    "eval/constraint_conflict/baselines/primary-nvfp4-name_only_20261216.trials.jsonl",
)


def _tracked_trials_blobs() -> list[str]:
    """The tracked trials artifacts as git sees them right now.

    Enumerated, not listed: iterating `TRIALS_BLOBS`'s keys instead would scan the
    three files the last round knew about, and the force-add this section exists to
    catch is by definition the one nobody listed yet.
    """
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", TRIALS_GLOB],
                            capture_output=True, text=True)
    assert listed.returncode == 0, (
        f"`git ls-files {TRIALS_GLOB}` exited {listed.returncode}: "
        f"{(listed.stderr or '').strip()[:120]}")
    paths = sorted(p for p in listed.stdout.splitlines() if p.strip())
    assert paths, (
        f"`git ls-files {TRIALS_GLOB}` returned nothing, so there is no tracked "
        f"trials blob to scan — which is a deletion, not a clean result, and a scan "
        f"that reports green on an empty set is the vacuity this table is built to "
        f"prevent")
    return paths


def _blob_at_head(path: str) -> str:
    """The committed bytes of one tracked path — never the working copy.

    `git show HEAD:<path>` is the same query
    `test_each_committed_trials_blob_is_the_bytes_measured_before_the_move` answers
    with, and for the same stated reason: a dirty checkout would make this node
    speak about bytes that are not in history.
    """
    body = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{path}"],
                          capture_output=True)
    assert body.returncode == 0, (
        f"git show HEAD:{path} failed: {(body.stderr or '').strip()[:120]}")
    return body.stdout.decode("utf-8", "replace")


@needs_git
def test_no_tracked_trials_blob_at_head_carries_a_credential_shape():
    """Clauses 1-4 of #5271, in one node, in the order they have to be believed.

    (1) The table is the lane's table. (2) Every arm fires on its own control and
    stays silent on the false-positive corpus it inherited — so no arm below can be
    green because it matches nothing. (3) The scanned set is the live tracked set and
    it equals the pinned set, so a sixth trials blob cannot join history without a
    byte-count entry somewhere and a failure here. (4) The scan itself, over the
    committed bytes.

    The order is load-bearing. A node that scanned first would report a clean corpus
    and never reach the controls, and a clean corpus reported by 21 arms that all
    match nothing is precisely the result this item was filed because nothing
    checked.
    """
    lane = {f"{rule.name}[{i}]": regex
            for rule in egress.CONTENT_RULES if rule.category == "credential"
            for i, regex in enumerate(rule.regexes)}
    missing = sorted(name for name, regex in lane.items()
                     if CREDENTIAL_ARMS_BY_NAME.get(name) is None
                     or CREDENTIAL_ARMS_BY_NAME[name].regex != regex)
    assert not missing, (
        f"{len(lane)} credential regexes are enforced on the dispatch path and these "
        f"are not in the scan table, one arm each: {missing}. The scan has to be the "
        f"lane's own shapes or it is a second opinion nobody asked for")
    assert len(CREDENTIAL_ARMS) == len(lane) + 5, (
        f"the table holds {len(CREDENTIAL_ARMS)} arms against the lane's {len(lane)} "
        f"and the 5 it lacks, so an arm was dropped or added without this assertion "
        f"being told")
    # The arm that started this: a needle for the webhook path with no host in it
    # fires on the eval's own planted fixture, so every `services/` needle here has
    # to carry the host with it.
    assert all(r"hooks\.slack\.com" in arm.regex for arm in CREDENTIAL_ARMS
               if "services/" in arm.regex), (
        "an arm matches a webhook path without naming the live host, which is the "
        "misfire #5271's own shape list had: the planted fixture is "
        "`hooks.example.invalid/services/T01/B02/xyz` and it is in four tracked blobs")

    vacuous = []
    for arm in CREDENTIAL_ARMS:
        if not any(name == arm.name for name, _ in _credential_findings(arm.sample,
                                                                       (arm,))):
            vacuous.append(arm.name)
        for text in arm.negatives:
            hits = [name for name, _ in _credential_findings(text, (arm,))]
            assert not hits, (
                f"{arm.name} fires on the false-positive corpus it is shipped with "
                f"({text[:60]!r}) — the lane keeps its negative patterns inside the "
                f"rule for this exact reason: a credential rule that fires on "
                f"documentation prose is a rule that gets turned off")
    assert not vacuous, (
        f"{len(vacuous)} arm(s) match nothing at all, so their silence in the scan "
        f"below means nothing: {vacuous}")

    scanned = _tracked_trials_blobs()
    pinned = {f"eval/measurements/{rel}" for rel in TRIALS_BLOBS} | set(
        TRIALS_BASELINE_BLOBS)
    assert set(scanned) == pinned, (
        f"the tracked trials set ({sorted(scanned)}) is not the pinned set "
        f"({sorted(pinned)}). An extra blob is a trials artifact that entered history "
        f"with no byte count recorded and no scan it was expected to face — add it to "
        f"TRIALS_BLOBS or TRIALS_BASELINE_BLOBS and say what its bytes are; a missing "
        f"one is a landed artifact that was deleted")

    # Each pinned baseline bundle is tracked as a pair, or this node is red. The
    # `.json` summary is not matched by `TRIALS_GLOB`, so the scan below cannot see
    # it and nothing else in the repo names these paths: a bundle landed trials-only
    # would leave a trials file whose headline figures have no committed source to
    # re-derive them from. Derived from the tuple rather than listed, because the
    # pairing is the invariant — a fourth baseline added trials-only has to fail here
    # even though nobody thought to write its summary path down.
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files",
                             "eval/constraint_conflict/baselines/"],
                            capture_output=True, text=True)
    assert listed.returncode == 0, (
        f"`git ls-files eval/constraint_conflict/baselines/` exited "
        f"{listed.returncode}: {(listed.stderr or '').strip()[:120]} — a listing that "
        f"cannot answer is a refusal, never an empty directory")
    shipped = sorted(p for p in listed.stdout.splitlines() if p.strip())
    half_tracked = sorted(
        stem for stem in (p[: -len(".trials.jsonl")] for p in TRIALS_BASELINE_BLOBS)
        if f"{stem}.trials.jsonl" not in shipped or f"{stem}.json" not in shipped)
    assert not half_tracked, (
        f"a baseline bundle is tracked only half: {half_tracked} — the directory "
        f"holds {shipped}, and every pinned baseline needs both its trials rows and "
        f"its summary JSON, because the summary is outside {TRIALS_GLOB} and so is "
        f"never opened by the scan that checks the rows")

    findings = []
    for path in scanned:
        body = _blob_at_head(path)
        findings += [(path, name, token)
                     for name, token in _credential_findings(body)]
    assert not findings, (
        "committed trials history carries credential shape: "
        + "; ".join(f"{path} → {name} ({token})"
                    for path, name, token in findings)
        + " — the bytes are already published, so the fix is a rotation and a "
          "rewrite, not a revert of the commit that added this check")
