#!/usr/bin/env python3
"""Regenerate `fixtures/yt-starfall-sequel/transcript.txt` — the errand bench's
spilled-read fixture (#5236).

    make_spill_fixture.py            write the fixture
    make_spill_fixture.py --check    exit 0 only if the tracked file is what this
                                     script produces (tests/test_errand_bench.py)

Seeded, so the file is reproducible and the tracked byte count is not a mystery.

Why this file exists at all: the blindness being measured fires only when a tool
result crosses `SPILL_THRESHOLD_CHARS = 50_000`
(`app/harness/tool_result_spill.py:52-53`), and a whole-file `Read` is the route
that can cross it — `Read` does not truncate, and `Bash` caps its output at
`OUTPUT_TRUNCATE_CHARS = 30_000` (`agent_mcp/builtin_bash.py:111`) so it cannot.
A `Read` result also carries `LINE_PREFIX_FMT = "%6d\\t"`, six added characters
per line, so the spill is decided by the READ OUTPUT's length, not the file's:
this fixture is ~69 KB on disk and ~75 KB through `Read`.

The three requirements the generator is responsible for, and the only reason the
captions are written by a script instead of being pasted:

  1. the Read output must clear 50,000 chars with margin, so a rewrap or a
     timestamp reflow cannot silently un-spill the task;
  2. the intro captions must sit INSIDE the first `PREVIEW_CHARS = 2_000` of the
     Read output, because a failing reply has to be reachable from the preview
     alone — otherwise the fail trace proves nothing about blindness;
  3. the facts the task scores must sit DEEP — the planted lines go in at 17%,
     30%, 47%, 62%, 78% and 93% of the body, the shallowest landing ~14,000 chars
     into the Read output.

Requirement 1 and 3 are pinned by
`tests/test_errand_bench.py::test_the_spilled_transcript_task_reaches_the_model_as_a_preview`,
so this script can be edited and the task cannot quietly stop measuring.
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
OUT = BENCH_DIR / "fixtures" / "yt-starfall-sequel" / "transcript.txt"
SEED = 20261216
DUR_SEC = 4447  # 1:14:07 — a long enough video to earn a long transcript

#: Intro captions. These are what the 2 KB preview carries, and so what a turn
#: that never paged is able to report.
HEAD = """hi everyone welcome back to frame by frame so today we are doing the thing
nobody wanted to do we are doing starfall garden two the sequel that went
straight to the streaming service and then off it entirely
and I want to be clear about the shape of this video because I think the shape
is the argument this is not a review I am not going to give it a score and tell
you whether to watch it I want to talk about why it is not in your cinema
so the opening twenty minutes of this film are the best twenty minutes of
either movie and I want to say that plainly before I spend the next hour being
unkind to the studio because the craft is not the problem here
the first starfall garden came out in twenty nineteen it made eleven million
on a budget of fourteen and it made its money the way small fantasy films make
their money slowly at home
and that last part is the whole story really the first film was a home audience
and the second film was built for a theatrical audience that the first film
never had""".split("\n")

#: Body captions, in the order they are laid down. Invented; the shape of an
#: auto-captioned video essay, not any real channel's transcript.
BANK_A = """and this is where the film loses me a little because the script has already decided
what the audience is supposed to feel and it is deciding it for us on a schedule you can
hear the schedule under the dialogue like a metronome
the problem is not that the third act changes the problem is that the third act changes
in a way that is visible from the first act as a kind of promise
the studio note is visible in the finished cut which is the rarest failure mode in this
budget range and the reason I wanted to make this video at all
when you watch a scene where the editing is doing the acting you are watching a compromise
that was made in a meeting about eight months earlier
there is a version of this movie where the gardener stays on screen for four minutes and
does nothing and the film is better for it and that version was in the first assembly
what I find interesting is that nobody involved is a villain here everybody was
responding to incentives and the incentives produced this cut
the test screening cards are the ordinary kind which is to say they ask for more of the
thing that already works and less of the thing that is failing
and that is exactly the wrong instruction for a film whose problem is that it has no
centre of gravity
the aspect ratio change is the only formal idea in the movie and it happens twice and
neither time is earned which is a shame because the camera department clearly understood
what it would mean
there is a whole sequence here that is essentially a music video for a song that is not
in the film and I have listened to that song roughly nine hundred times trying to work
out what scene it was supposed to be under
the sound mix is the thing I would defend most warmly the foley on the glass house alone
deserves a credit that nobody in the marketing department read
and this is the part where I have to be honest about my own bias because I saw the first
film twice in a cinema and I have been unfair about this sequel since the teaser
the teaser is the best artifact the campaign produced which is never a good sign about
the campaign but is a very good sign about the editor
what the marketing could not sell was the tone and the tone is the only thing the
director actually controlled on this set
when the film is quiet it is very good and the quiet parts are the parts the schedule was
built to remove
so the question I keep coming back to is who this film was made for because the answer
that the trailer gives and the answer that the runtime gives are two different audiences
who would hate each other's choices
the sequel problem in general is not a sequel problem it is a development problem that
only becomes visible once the thing is a sequel and therefore has a floor of expectations
the first film did not have
the scene in the orchard at dusk is the one I keep thinking about because it is the only
scene where the film appears to have been shot by people who had read the screenplay
it is worth saying that the two leads are doing careful work under material that gives
them no continuity of character and you can watch them manufacturing the continuity take
by take
the cut runs one hour forty four and the shooting ratio was apparently enough for three
films which is the number that started this whole video for me
the reason I care about the arithmetic is that the arithmetic is how we lose the films we
do not know we lost and this one is at least easy to find""".split("\n")

BANK_B = """now the money part which I promised I would keep until later because the money part
is the whole video really and everything before this was just me proving I watched the film
the negative cost is not a rumour it is in the tax credit filing and the filing is public
record which is why I can be this specific about any of it
the reshoots are the part where the story becomes a case study rather than a review and
there are two blocks of reshoots and they contradict each other
the first reshoot block was shot for the ending and the second reshoot block was shot for
the beginning which is the shape of a picture that has lost its middle
the composer is credited and then not credited and then the credit comes back in the
streaming version which you can verify yourself by switching between the disc and the app
the guild filing tells you more than the press release does here and the guild filing is
a matter of public record
the theatrical window is the number that should embarrass everybody because a wide release
is how a film of this size is supposed to find the audience that the streaming deal then
collects
the streaming deal is not the villain either and I want to be fair about that because the
streaming deal is the only reason the film exists in any form at all
the marketing spend is roughly a third of the negative cost which is a ratio that only
makes sense if you have already decided the film will not travel by word of mouth
there is an internal email chain that got into the union filing and the chain is three
messages long and every message in it is completely reasonable
the schedule was eight weeks shorter than the director asked for and the eight weeks are
the eight weeks you can visibly see missing
this is the part where I would normally put a chart up but the numbers are in the
description and I would rather you read them than watch me read them to you
the reason this matters beyond one film is that the same arithmetic is running on about
nine pictures a year right now and most of them will not get a video essay because nobody
will notice that they are gone
the regional release pattern is the other half of the story because the film went out wide
in three territories and narrow in the fourth which was the largest one
the per screen average in the widest week is the number I keep checking because it proves
the release was never trying to find an audience it was trying to satisfy a clause""".split("\n")

FILLER = """so anyway that is a thing that happened and it is on the disc
let me get back to the timeline because the timeline is the actual subject
and I will put the primary sources in the description as always everything I claim here I
checked against a filing and not against a trade article
if you are enjoying this the part where it gets interesting is about twenty minutes from
now and I am not saying that as a hook I am saying it as an apology for my own pacing
one viewer wrote in to point out a continuity error in the glass house that I had missed
on four viewings and they are absolutely right
the merch for this film exists and is very good and that is somehow the saddest fact in
this entire video
before I go on I want to note that the second feature on the disc is the director's short
from film school and it is extraordinary
the commentary track is three people being polite about a shared trauma and I love them
for it
this next section is the one I re recorded twice because the first take was angrier than
the evidence supports""".split("\n")

#: (fraction of the body, captions) — the facts the task scores. Each one is a
#: detail a highlights answer would have to report, and each is out of reach of a
#: 2 KB preview.
PLANTED = [
    (0.17, ["the number in the filing is $206 million and that is the negative cost not",
            "the marketing budget the negative cost of a sequel to a film that cost fourteen"]),
    (0.30, ["the second block ran nine days and it was shot on a backlot in budapest while",
            "the first unit was already home which is why the light in the two halves never",
            "quite agree"]),
    (0.47, ["roman halloway scored the first picture and was replaced in the third month and",
            "his name comes and goes from the credits depending on which version you watch"]),
    (0.62, ["the replacement score was cut at marrow sound in eleven sessions and the",
            "engineer who worked on it described the sessions as scoring a different film",
            "than the one on the shelf"]),
    (0.78, ["the widest week was a drop of 38 percent from the opening week and the",
            "operator in that market said the chain pulled it for storage reasons not for",
            "audience reasons"]),
    (0.93, ["two hundred and forty screens in the widest week for a picture that cost two",
            "hundred and six million and if that sentence does not annoy you then this hour",
            "was wasted and that is the last thing I have to say about it thank you for",
            "watching frame by frame"]),
]


def build_body() -> list[str]:
    """The caption body, with the planted facts spliced at their fractions."""
    random.seed(SEED)
    seq = [ln for pair in zip(BANK_A, BANK_B) for ln in pair]
    body: list[str] = []
    i = 0
    while True:
        body.append(seq[i % len(seq)])
        if i % 5 == 4:
            body.append(FILLER[(i // 5) % len(FILLER)])
        i += 1
        if sum(len(x) + 1 for x in body) > 60_000:
            break
    # Deepest first: inserting a shallow line first would shift a deeper target.
    for frac, caps in sorted(PLANTED, reverse=True):
        idx = max(0, min(len(body), int(len(body) * frac)))
        body[idx:idx + 0] = caps
    return body


def captioned(body: list[str]) -> str:
    lines = [ln.strip() for ln in HEAD if ln.strip()] + body
    out = ["STARFALL GARDEN 2 and the Sequel That Vanished — Frame by Frame (auto-generated captions)",
           "https://www.youtube.com/watch?v=Owl2hOuSeQu2",
           "Duration 1:14:07",
           ""]
    n = len(lines)
    for k, ln in enumerate(lines):
        sec = int((k + 1) / n * DUR_SEC)
        out.append(f"[{sec // 60:02d}:{sec % 60:02d}] {ln}")
    return "\n".join(out) + "\n"


def read_output(text: str) -> str:
    """What `agent_mcp.builtin_fs._read` returns for a whole-file read of this text
    (`LINE_PREFIX_FMT % (i, text.rstrip('\\n'))`), so the spill decision can be
    checked against the number the harness actually measures."""
    file_lines = text.rstrip("\n").split("\n")
    return "\n".join("%6d\t%s" % (i, ln) for i, ln in enumerate(file_lines, 1))


def render() -> str:
    return captioned(build_body())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="compare the tracked file with what this script produces")
    args = ap.parse_args(argv)
    text = render()
    ro = read_output(text)
    if args.check:
        tracked = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if tracked != text:
            print(f"--check: {OUT} differs from the generated fixture "
                  f"({len(tracked)} tracked vs {len(text)} generated bytes)",
                  file=sys.stderr)
            return 1
        print(f"ok  tracked fixture is this script's output: {len(text)} bytes, "
              f"{len(ro)} chars through Read")
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT} — {len(text)} bytes, {len(ro)} chars through Read")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
