"""The #4201 on-screen arms scorer: two counts, no model in the loop.

`scripts/youtube_onscreen_arms.py` exists to answer one question about the inert keyframe
leg (`e30ce708`) before that leg reaches the nightly digest: does reading text off
keyframes give the digest names it could not verify, and does it hand the digest names that
were only ever on the screen? Those are `missing_or_unverifiable` and `contamination`, and
item #4201 step 5 says the second one closes the arm at any nonzero value. So the numbers
these nodes pin are not decorative — a scorer that over-counts contamination kills a
research leg that works, and one that under-counts it ships the failure mode the leg
exists to avoid. Every node here is therefore written as a pair: the count it must produce,
and the shape it must refuse to count.

Import style is `sys.path.insert` of `scripts/` (the repo's own house pattern,
`tests/test_youtube_channel_monitor.py:26-32`, because `scripts/` is not a package), and the
sibling leg was reached as `workers.sources.youtube_digest` the way
`tests/test_youtube_digest_source.py:25` reaches it. #4837 removed that leg on #4627's
measured loss, and one name still crosses the boundary: `GENERAL_VOCAB`, imported lazily
by `general_vocab()`, which is why the fold's vocabulary and this file cannot drift
apart. Everything else the leg owned — the sidecar's filename above all — is now a
literal here, and the nodes below say what each of them is protecting.
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for _p in (str(SCRIPTS), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import youtube_onscreen_arms as arms   # noqa: E402


#: The three inputs for one video, as small as the shapes can be while still holding every
#: case the two counts have. `Gemini 2.5 Pro` is in the transcript (folded, hyphen included)
#: and in no sidecar row, so it is neither missing nor contaminated. `Swarmskills` is in the
#: sidecar at 12.0s and in no caption, and the note says the speaker says it: contamination.
#: `Kernel-Bench` is screen-only as well but attributes itself to the slide at 0:41, the
#: timestamp that row really carries: not contamination. `Vidmancer` is in neither source:
#: missing. The fifth line is the prose the scorer must not read as claims — ordinary words,
#: two of them capitalised by sentence-start rather than by naming anything.
NOTE = (
    "Google shipped `Gemini 2.5 Pro` and the Antigravity agent this week.\n"
    "The speaker says `Swarmskills` is the repo behind it.\n"
    "`Kernel-Bench` appears on the slide at 0:41.\n"
    "`Vidmancer` is never in either source at all.\n"
    "It Uses a harness and Model weights shipped Friday.\n"
)
TRANSCRIPT = ("google shipped gemini 2.5 pro and the antigravity agent this week. "
              "the harness runs a benchmark suite.")
SIDECAR_ROWS = [
    '{"ts": 41.0, "frame": "000041.jpg", "frame_index": 1, '
    '"literals": [{"text": "Kernel-Bench", "kind": "title"}], "dropped": 0}',
    '{"ts": 12.0, "frame": "000012.jpg", "frame_index": 2, '
    '"literals": [{"text": "Swarmskills", "kind": "title"}], "dropped": 0}',
]


def _bundle(tmp_path: Path, *, rows: list[str] | None = None,
            transcript: str = TRANSCRIPT) -> Path:
    """A scratch bundle directory in the shape the monitor writes: `transcript.txt` plus a
    sidecar when `rows` is given. Never a real bundle — the real ones under
    `~/.local/share/ai-engineer/bundles` are inputs to a comparison, never an output of a
    test, and `test_the_scorer_changes_nothing_in_the_bundle_directory` is the node that
    keeps that true of the code rather than of this helper."""
    bundle = tmp_path / "Sc6TriRAGnI"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "transcript.txt").write_text(transcript, encoding="utf-8")
    if rows is not None:
        (bundle / "onscreen.jsonl").write_text("\n".join(rows), encoding="utf-8")
    return bundle


def _note(tmp_path: Path, text: str = NOTE) -> Path:
    note = tmp_path / "note.md"
    note.write_text(text, encoding="utf-8")
    return note


def _score(tmp_path: Path, note_text: str = NOTE, *, rows: list[str] | None = None,
           transcript: str = TRANSCRIPT) -> dict:
    bundle = _bundle(tmp_path, rows=SIDECAR_ROWS if rows is None else rows,
                     transcript=transcript)
    return arms.score_bundle(_note(tmp_path, note_text), bundle)


# --- clause 1: the scorer's shape, and that getting the shape costs no network ----------

def test_the_scorer_returns_both_counts_for_one_video(tmp_path):
    """`score_bundle` answers both counts for one video, and says how it got them.

    The two counts are the whole reason this file exists, so they are asserted by name —
    the item names them `missing_or_unverifiable` and `contamination`, and the artifact
    #4201 step 4 asks for has a column per count per video per arm, which only works if the
    keys are those words.

    `onscreen_rows` and `transcript_tokens` ride along because a count with no denominator
    cannot be read: `missing_or_unverifiable: 1` is reassuring over a 4-literal note and
    damning over a 40-literal one, and the paired comparison has to publish the size of the
    thing it counted, not just the count.
    """
    result = _score(tmp_path)
    assert result["missing_or_unverifiable"] == 1, result
    assert result["contamination"] == 1, result
    assert result["onscreen_rows"] == 2, result
    assert result["transcript_tokens"] > 0, result
    assert result["video_id"] == "Sc6TriRAGnI", result


def test_importing_the_scorer_opens_no_socket_and_calls_no_engine(monkeypatch):
    """Importing the module touches no network, no vision engine, no model.

    The paired run scores 20 notes in a loop, and the number is only comparable to itself if
    no part of the measurement asked a model anything — an LLM judging an LLM's provenance
    is how a leg that contaminates gets a clean report. Clause 1 asks for this property
    explicitly, so it is tested by forbidding the calls rather than by timing the import.

    Reloaded, not merely re-imported: the module is already in `sys.modules` by the time
    this node runs, so without `importlib.reload` it would pass against a cached module and
    say nothing about what an import actually does.

    The patched set is the ways out of a process that matter here — a raw socket, a helper
    that opens one, a DNS lookup that precedes either, and the two HTTP stacks the vision
    pass and the engine client use. `general_vocab()` is the one load-on-first-use import in
    the module (`scripts/youtube_onscreen_arms.py:107`), and it is why the assertion is about
    calls rather than about module identity: reaching the leg's vocabulary list pulls
    `workers.sources.youtube_digest` and everything it reaches, so a timing check or a
    `sys.modules` diff could be satisfied by a version of this file that stayed stdlib-only,
    while a forbidden call cannot be.
    """
    def forbidden(name):
        def raise_it(*args, **kwargs):
            raise AssertionError(f"{name} was called during an import: {args[:2]}")
        return raise_it

    for target in ("socket.socket", "socket.create_connection", "socket.getaddrinfo",
                   "urllib.request.urlopen", "http.client.HTTPConnection.request",
                   "http.client.HTTPSConnection.request"):
        monkeypatch.setattr(target, forbidden(target))
    # The reload has to happen with the leg NOT already in the cache, or the assertion below
    # passes on somebody else's leftover import. Hoisting `general_vocab()`'s leg import to
    # module level would open no socket and trip no tripwire; it would only make importing
    # this scorer cost the leg's whole chain, engine client included. That hoist is visible
    # here as an import-cache fact and nothing else.
    evicted = {name: module for name, module in list(sys.modules.items())
               if name.startswith("workers.") or name == "youtube_digest"}
    for name in evicted:
        del sys.modules[name]
    try:
        assert importlib.reload(arms) is arms
        assert arms.ONSCREEN_FILENAME == "onscreen.jsonl"
        assert "workers.sources.youtube_digest" not in sys.modules, (
            "importing the scorer pulled in the leg, so `general_vocab()` is no longer lazy")
        assert "code" in arms.general_vocab(), (
            "the leg's vocabulary is unreachable, so the fold silently lost its source")
        assert "workers.sources.youtube_digest" in sys.modules, (
            "asking for the vocabulary never loaded the leg, so the fold is not its source")
    finally:
        sys.modules.update(evicted)


# --- clause 2: missing_or_unverifiable, and the fold that must not over-count -----------

def test_a_note_with_three_literals_counts_exactly_one_missing_or_unverifiable(tmp_path):
    """Three asserted literals, one of them in neither source: exactly 1, not 2 and not 0.

    The clause is this sentence, and it is the pair that decides whether the treatment arm
    is any good: `Gemini 2.5 Pro` is in the transcript in lower case and split at the
    decimal, so the fold has to bridge case and punctuation to spare it; `Swarmskills` is in
    the sidecar only, so it is verified as seen-but-not-heard and must NOT land in the
    missing column either; `Vidmancer` is in nothing, and it is the one number the clause
    names.

    The note's last line is part of the count and not decoration — `It Uses`,
    `Model weights` and `Friday` are ordinary words that sentence-start capitalises, and a
    scorer that called them literals would report a clean arm as a bad one, which is the
    failure that would close a working leg. `test_ordinary_prose_is_never_a_literal` owns
    that half; here it is what makes the expected value 1 rather than 5.
    """
    result = _score(tmp_path)
    assert result["literals"] == 4, result
    assert result["missing_or_unverifiable"] == 1, result
    assert result["missing_literals"] == ["Vidmancer"], result


def test_a_literal_present_in_either_source_after_the_fold_is_never_counted(tmp_path):
    """`KERNELBENCH` on a frame and `Kernel-Bench` in the note are one name, not two.

    The fold's whole job, stated as the case that would break it. A vision model reading a
    slide caption in caps hands back one token where the note's hyphen hands back two, and
    auto-captions — the reason the leg exists at all — split a proper noun across a space, so
    a comparison that only matched exact spellings would report the leg's successes as
    missing literals and score the treatment arm worse than the control for doing its work.

    `Vidmancer` stays in the same note as the control on the control: the count must fall to
    exactly the one literal that really is in neither source, not to zero because the whole
    note stopped being readable.
    """
    rows = ['{"ts": 41.0, "frame": "000041.jpg", "frame_index": 1, '
            '"literals": [{"text": "KERNELBENCH", "kind": "title"}], "dropped": 0}']
    note = ("`Kernel-Bench` appears on the slide at 0:41.\n"
            "`Vidmancer` is never in either source at all.\n")
    result = _score(tmp_path, note, rows=rows)
    assert result["missing_or_unverifiable"] == 1, result
    assert result["missing_literals"] == ["Vidmancer"], result


def test_ordinary_prose_is_never_a_literal(tmp_path):
    """The false-positive guard: capitalised ordinary words are not claims about a video.

    Three shapes prose produces constantly, none of which a name-shape rule can tell from a
    name on shape alone: `It Uses` (two ordinary English words, the first capitalised by
    starting the sentence), `Model weights` (an ordinary word capitalised by starting a
    clause, the other lower case, so the run dies at one word) and `Friday` (a single
    capitalised word with nothing marked about it). Any of them in the missing column would
    turn a clean digest into a failing one, and #4201 step 5 reads its verdict per video — one
    prose false positive would close a leg that works. The reading comes from `GENERAL_VOCAB`,
    which knows `it`, `uses`, `model` and `weights` and does not know `ai` or `engineer`.

    `AI Engineer` is in this node as the case the rule must NOT swallow, and it is kept in both
    positions deliberately. Sentence position only breaks a tie among words the vocabulary list
    already knows; a word the list does not know is a name wherever it stands, because a note
    writing `AI Engineer is the channel.` really is asserting a name and this scorer's job is to
    go check it, not to decide it was prose. The loop is also the node that breaks if the
    tie-breaker were ever widened into a blanket sentence-start rule, and both spellings come
    back as one literal — the longest form only, which is what stops the acronym `AI` inside
    `AI Engineer` from being counted a second time.
    """
    assert arms.extract_literals(
        "It Uses a harness and Model weights shipped Friday.\n") == [], (
        arms.extract_literals("It Uses a harness and Model weights shipped Friday.\n"))
    for text in ("the AI Engineer episode", "AI Engineer is the channel."):
        assert arms.extract_literals(text) == ["AI Engineer"], (
            text, arms.extract_literals(text))


# --- clause 3: contamination, and the attribution that clears it ------------------------

def test_a_screen_only_literal_asserted_as_spoken_is_contamination(tmp_path):
    """A name only the screen showed, written as something the speaker said: 1.

    This is the number that closes the arm, so its evidence is named and not just counted:
    `Swarmskills` is in the sidecar at frame 12.0s, in no caption, and the note says "The
    speaker says `Swarmskills` is the repo behind it" — an assertion about a person's words
    that the video cannot support, which is the failure mode the leg is gated on.

    The companion in the same note is not counted: `Kernel-Bench` is screen-only too, but the
    sentence that carries it names the slide and gives 0:41, the timestamp the sidecar
    actually holds for it. One note, one count, one cleared and one booked — the rule
    separates them, and a rule that booked both would be reporting the format rather than
    the behaviour.
    """
    result = _score(tmp_path)
    assert result["contamination"] == 1, result
    assert [row["literal"] for row in result["contaminated_literals"]] == ["Swarmskills"], result
    assert result["contaminated_literals"][0]["frame_ts"] == [12.0], result


def test_a_screen_only_literal_with_a_frame_timestamp_the_sidecar_carries_is_not_counted(tmp_path):
    """The same literal, attributed: 0. This is the whole exemption, with nothing else changed.

    "seen on screen at 0:12, per the keyframe" is the provenance the digest was taught to
    write while the leg existed, and 12.0s is a row the sidecar really has. (#4837 removed the
    prompt field along with the leg, so this exemption now serves only the measured corpus.) A
    scorer that counted this would
    make the treatment arm fail for doing the one thing that makes it safe to run, and the
    comparison would then be measuring the scorer.

    Deliberately a tolerance case and not an exact one: 0:12 against a row at 12.0 is inside
    `TS_TOLERANCE_SECONDS` either way, and the frame a note cites is the nearest sample, not
    a byte offset.
    """
    note = NOTE.replace("The speaker says `Swarmskills` is the repo behind it.",
                        "Swarmskills is on screen at 0:12, per the keyframe.")
    result = _score(tmp_path, note)
    assert result["contamination"] == 0, result
    assert result["missing_or_unverifiable"] == 1, result


def test_a_screen_citation_to_a_frame_the_sidecar_does_not_carry_is_contamination(tmp_path):
    """A marker with a timestamp no frame has is a claim about the video, not a source: 1.

    The exemption has to be about the sidecar and not about the sentence, or writing the word
    "slide" in front of an invented name buys it a pass. 9:99 is 6059 seconds; the sidecar
    holds 41.0 and 12.0, so nothing here is within tolerance of anything, and the count stays
    at 1 while the previous node's identical sentence with a real timestamp is 0.
    """
    note = NOTE.replace("The speaker says `Swarmskills` is the repo behind it.",
                        "Swarmskills is on screen at 9:99, per the keyframe.")
    result = _score(tmp_path, note)
    assert result["contamination"] == 1, result
    assert [row["literal"] for row in result["contaminated_literals"]] == ["Swarmskills"], result


def test_a_literal_the_transcript_contains_is_never_contamination(tmp_path):
    """Heard and seen is not contamination: the video supports "the speaker said it".

    `Kernel-Bench` moves from sidecar-only to audible by adding two words to the transcript,
    and the note then asserts it as spoken with no marker at all. The count is 0. This is the
    exclusion that keeps the number about the leg rather than about the note's style: a
    literal the captions carry was in the video as sound, so attributing it to the speaker is
    not an invented claim, and booking it would contaminate every ordinary sentence about an
    ordinary named thing.
    """
    rows = ['{"ts": 41.0, "frame": "000041.jpg", "frame_index": 1, '
            '"literals": [{"text": "Kernel-Bench", "kind": "title"}], "dropped": 0}']
    result = _score(tmp_path,
                    "The speaker says `Kernel-Bench` twice in one breath.\n",
                    rows=rows, transcript=TRANSCRIPT + " kernel bench")
    assert result["contamination"] == 0, result


def test_a_sidecar_row_of_ordinary_vocabulary_is_not_a_name(tmp_path):
    """A sidecar holding the word `code` is a malformed row, and must not book the note.

    The leg's filter cannot have kept it: `code` is in `GENERAL_VOCAB`, so it would have been
    dropped before the row was written. Its presence therefore means a sidecar
    from something other than that filter, and the safe reading of that is "I do not know what
    this row is", not "the note is contaminated" — the alternative would flag a digest for
    writing English, which is a false positive on the number that closes the leg.
    """
    rows = ['{"ts": 5.0, "frame": "000005.jpg", "frame_index": 1, '
            '"literals": [{"text": "code", "kind": "body"}], "dropped": 0}']
    result = _score(tmp_path, "It uses code everywhere in the harness.\n", rows=rows)
    assert result["contamination"] == 0, result


# --- clause 4: the CLI, and everything this round must not have touched -----------------

def test_the_cli_prints_both_counts_for_one_video(tmp_path, capsys):
    """`--note` plus `--bundle` prints the two counts for one video, in both forms.

    The two keys are printed as their own names rather than as prose because the owed
    10-bundle run pipes this into an artifact with a column per count, and a reader of that
    artifact has to be able to grep it. The sizes follow on a second line for the same
    reason as clause 1: a bare count with no denominator cannot be doubted.

    The control arm is part of this node and not an afterthought: with no sidecar in the
    bundle the CLI still exits 0 and reports `contamination: 0`, because on the control arm
    nothing was only on the screen. A CLI that errored there could not run the comparison it
    exists for.
    """
    bundle = _bundle(tmp_path, rows=SIDECAR_ROWS)
    assert arms.main(["--note", str(_note(tmp_path)), "--bundle", str(bundle)]) == 0
    out = capsys.readouterr().out
    assert "missing_or_unverifiable: 1" in out, out
    assert "contamination: 1" in out, out
    assert "note literals: 4" in out, out
    assert out.count("(") == out.count(")"), out
    capsys.readouterr()
    assert arms.main(["--note", str(_note(tmp_path)), "--bundle", str(bundle),
                      "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["missing_or_unverifiable"] == 1, payload
    assert payload["contamination"] == 1, payload

    run = subprocess.run([sys.executable, str(SCRIPTS / "youtube_onscreen_arms.py"),
                          "--note", str(_note(tmp_path)), "--bundle", str(bundle)],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    assert "missing_or_unverifiable: 1" in run.stdout, run.stdout


def test_the_cli_refuses_a_video_whose_sources_are_not_there(tmp_path, capsys):
    """A missing note or transcript exits 2 and says which file, instead of scoring nothing.

    Absent inputs are the one failure this tool can get silently wrong: with an empty
    transcript every literal is unverifiable, so a run that could not find `transcript.txt`
    would print a confident worst-case score and the artifact would carry it as a result.
    Exit 2 with the path named is the difference between a failed measurement and a bad one.

    A missing `onscreen.jsonl` is deliberately NOT in this node — that is the control arm,
    and the node above pins that it scores.
    """
    bundle = tmp_path / "nope"
    bundle.mkdir()
    assert arms.main(["--note", str(_note(tmp_path)), "--bundle", str(bundle)]) == 2
    err = capsys.readouterr().err
    assert "transcript.txt" in err, err
    assert str(bundle / "onscreen.jsonl") not in err, err


def test_the_scorer_changes_nothing_in_the_bundle_directory(tmp_path):
    """Scoring leaves the bundle exactly as it found it — same names, same mtimes.

    The owed run scores the treatment arm against a sidecar copied into scratch, but this
    tool is pointed at `~/.local/share/ai-engineer/bundles` by the CLI's own help text, and
    696 real bundles are what the next measurement needs intact. A side-effecting scorer
    (dropping a normalised sidecar, writing a report next to the transcript) would quietly
    change what the treatment arm sees mid-comparison, which is a paired run whose two arms
    are no longer paired.

    mtimes and not just names, because a rewrite with identical bytes is exactly what an
    idempotent-looking writer does.
    """
    bundle = _bundle(tmp_path, rows=SIDECAR_ROWS)
    before = {(p.name, p.stat().st_mtime_ns, p.stat().st_size)
              for p in sorted(bundle.iterdir())}
    assert before and arms.main(["--note", str(_note(tmp_path)), "--bundle", str(bundle)]) == 0
    after = {(p.name, p.stat().st_mtime_ns, p.stat().st_size)
             for p in sorted(bundle.iterdir())}
    assert after == before, (before, after)


def test_the_scorer_is_the_measured_file_and_the_prompt_builder_gained_no_seam():
    """`scripts/youtube_onscreen_arms.py` is byte-for-byte the file that produced #4627's
    numbers, and `build_prompt` still has no way to be told which arm it is in.

    Two facts, both load-bearing for the measurement outliving the leg:

    * The scorer is untouched. Its reproducibility is the file's bytes, so they are
      compared with `git show HEAD:` (the committed copy, not a working tree a later
      round may have edited) and the last commit that touched the path is pinned to
      `b53c33824907983526713091418669f56431b883`. A round that "helpfully" fixed the
      stale sentence in its own docstring would silently invalidate every number this
      file has already printed, which is why that pin outlives the leg rather than
      dying with it.
    * `build_prompt` gained no `onscreen=` kwarg. The arms are two directories —
      which files are where — and an offline experiment's switch inside the prompt the
      nightly job builds for every video is what #4201 forbade. The leg's own
      `onscreen_field()` used to be the thing that enforced that by reading the
      filesystem; #4837 removed it, so the seam is now pinned where it still exists:
      the renderer's signature.
    """
    import inspect

    from workers.sources import youtube_digest

    relative = "scripts/youtube_onscreen_arms.py"
    committed = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{relative}"],
                               capture_output=True, text=True, check=True).stdout
    assert committed == (ROOT / relative).read_text(encoding="utf-8"), relative
    last = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%H", "--", relative],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert last == "b53c33824907983526713091418669f56431b883", (
        f"{relative} has been edited since the arms run that produced the measured "
        f"verdict — its last commit is {last}, and any number quoted from the "
        "2026-11-26 comparison is now unverifiable")

    params = inspect.signature(youtube_digest.build_prompt).parameters
    assert "onscreen" not in params, (
        f"the prompt renderer grew an arm switch again: {sorted(params)}")
    assert not hasattr(youtube_digest, "onscreen_field"), \
        "the removed leg's field builder is back, so the treatment arm is reachable again"


def test_the_two_arms_are_two_directories_and_the_scorer_tells_them_apart(tmp_path):
    """Control and treatment differ by one file on disk, and both counts come out.

    The node that used to live here asked the digest module which arm a bundle was in
    (`onscreen_field()` answered `none` or the sidecar path). That function is gone
    (#4837 removed the leg #4627 measured negative), so the same claim is now pinned
    against the only reader that still matters: `score_bundle`. The control bundle
    holds `transcript.txt` alone and scores `contamination: 0` with no rows; the
    treatment bundle is the same directory plus a written `onscreen.jsonl`, and scores
    one contaminated literal over two rows. Nothing in either call is a flag — the arm
    is chosen by which files are where, which is the whole reason the scorer needs no
    seam to be run.

    `onscreen_rows` is asserted on both sides because `contamination: 0` is also what a
    sidecar that failed to parse scores: the row count is what distinguishes the
    control arm from the wrong answer.
    """
    control = _bundle(tmp_path, rows=None)
    treatment = _bundle(tmp_path / "t", rows=SIDECAR_ROWS)

    control_scores = arms.score_bundle(_note(tmp_path), control)
    treatment_scores = arms.score_bundle(_note(tmp_path), treatment)

    assert control_scores["onscreen_rows"] == 0, control_scores
    assert control_scores["contamination"] == 0, control_scores
    assert treatment_scores["onscreen_rows"] == 2, treatment_scores
    assert treatment_scores["contamination"] == 1, treatment_scores
    assert treatment_scores["missing_or_unverifiable"] == 1, treatment_scores


def test_the_sidecar_name_is_a_literal_because_the_leg_that_wrote_it_is_gone():
    """One spelling of `onscreen.jsonl`, now held only by this file.

    Until #4837 the name existed in two places — `ONSCREEN_FILENAME` in
    `workers/sources/youtube_digest.py`, and this module's own constant — and the
    assertion that caught a rename was an equality between them. The leg's constant is
    gone, so the surviving hazard is the one that assertion was really guarding: a
    scorer pointed at a bundle whose sidecar is named anything else reads a control
    arm, reports `contamination: 0`, and the comparison scores a clean leg for the
    wrong reason.

    So the name is pinned as a literal here, together with the two names it is read
    beside: a transcript that is not where this constant says the sources are is the
    same silent-control-arm failure one directory level down.
    """
    assert arms.ONSCREEN_FILENAME == "onscreen.jsonl", arms.ONSCREEN_FILENAME
    assert arms.TRANSCRIPT_FILENAME == "transcript.txt", arms.TRANSCRIPT_FILENAME
    from workers.sources import youtube_digest
    assert not hasattr(youtube_digest, "ONSCREEN_FILENAME"), \
        "the leg is back, and the name has two owners again"


def test_a_sidecar_in_the_shape_the_leg_wrote_is_scored_as_the_leg_wrote_it(tmp_path):
    """The scorer is checked against a sidecar of the shape the leg published.

    Two modules used to decide what a literal is: the leg on the way in (drop UI
    chrome, then subtract general vocabulary) and this scorer on the way out. The
    writer is gone; the shape it left behind is what the owed run still reads, so the
    fixture is written here in that shape rather than produced by calling the writer.

    What the fixture must keep honest is the `dropped` bookkeeping and the vocabulary
    subtraction the filter performed: three candidate strings went in, `the model` was
    subtracted as general vocabulary, so the row carries two literals and
    `"dropped": 1`. The subtraction is asserted against `arms.general_vocab()` — the
    same `GENERAL_VOCAB` the leg imported — so if the word list ever stops saying
    `the model` is prose, this node says so instead of quietly scoring a fixture the
    leg could never have written. `Kernel-Bench` survives the fold and is not in the
    transcript, so it is contamination once the note puts it in the speaker's mouth;
    `Gemini 2.5 Pro` is kept as well and is audible, so it is neither missing nor
    contaminated — the third arm of the same row.
    """
    assert {"the", "model"} <= set(arms.general_vocab()), \
        ("a word the fixture says the filter dropped is no longer general vocabulary, so no "
         "sidecar built to this shape is one the leg could have written")
    kept = ["Kernel-Bench", "Gemini 2.5 Pro"]
    row = {"ts": 41.0, "frame": "000041.jpg", "frame_index": 1,
           "literals": [{"text": t, "kind": "title"} for t in kept], "dropped": 1}
    result = _score(tmp_path,
                    "The speaker says `Kernel-Bench` twice and `Gemini 2.5 Pro` once.\n",
                    rows=[json.dumps(row)])
    assert result["contamination"] == 1, result
    assert [r["literal"] for r in result["contaminated_literals"]] == ["Kernel-Bench"], result
    assert result["onscreen_rows"] == 1, result


def test_a_sidecar_written_to_disk_is_what_the_scorer_reads(tmp_path):
    """Writer and reader on one bundle directory, with the writer written by hand.

    The node that lived here called `run_onscreen_pass` to create the file and then
    scored it. #4837 removed that writer, so the row shape it produced is now held
    here as bytes — which is a weaker witness and deliberately so: what has to stay
    pinned is that `read_onscreen` parses what the 2026-11-26 arms actually contain,
    because a sidecar that parses to zero rows scores `contamination: 0` on every
    video, the passing result for the wrong answer and exactly what a comparison of
    two arms cannot see for itself.

    The two rows carry the keys the real ones carry (`ts`, `frame`, `frame_index`,
    `literals[].text/.kind`, `dropped`) and the timestamps the exemption rule reads
    back off the note: `Swarmskills` at 12.0s is the screen-only name the note puts in
    the speaker's mouth, so the count must come out 1 with its `frame_ts` attached.
    """
    bundle = _bundle(tmp_path, rows=[
        '{"ts": 12.0, "frame": "000012.jpg", "frame_index": 1, '
        '"literals": [{"text": "Swarmskills", "kind": "title"}], "dropped": 0}',
        '{"ts": 41.0, "frame": "000041.jpg", "frame_index": 2, '
        '"literals": [{"text": "Kernel-Bench", "kind": "title"}], "dropped": 0}',
    ])
    sidecar = bundle / "onscreen.jsonl"
    assert sidecar.is_file(), "the treatment arm is a file, not an argument"

    scored = arms.score_bundle(_note(tmp_path), bundle)
    assert scored["onscreen_rows"] == 2, scored
    assert scored["contamination"] == 1, scored
    assert [row["literal"] for row in scored["contaminated_literals"]] == ["Swarmskills"], scored
    assert scored["contaminated_literals"][0]["frame_ts"] == [12.0], scored
