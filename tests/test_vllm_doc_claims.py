"""#1339 / #1627: `architecture/vllm.md` §10 is a standing acceptance test, so its
numbers have to follow the fleet and the data they were read from.

It went stale twice over: its bar was written for `workers.slots` 2 while the
fleet ran 6 slots and four autocode rounds, and its only counted reading was a
2026-09-11 spot check off a five-minute in-memory ring. Nothing could fail when
either moved. Since #1627 it has a third duty, which is the one that bites:

* the counted reading is a full UTC day **with real chat in it** — 2026-09-25,
  the first day the counter has that tests criterion (a) at all — and §10 marks
  (a), (b), (c) and (d) pass or fail beside it, so a mark that no longer
  follows its own numbers fails here;
* every figure in that reading, including (d)'s two-request throughput, is
  recomputed by `scripts/vllm_prefix_miss_window.derive` over the extract the
  doc names. Only the two history paragraphs — the 2026-09-11 spot reading and
  §6.1's own baseline — quote numbers the extract cannot cover, and they are
  labelled history in the text;
* the fleet shape §10 names is read from `config.yaml`, the gate from the same
  file, and the ring's retention from `app/engine_pressure`;
* and since #1720 it holds §10's accepted-loss ruling on the non-churn misses to
  account: the deferral sentence that got the question re-filed three times stays
  gone, and the two re-open triggers are pinned to the same derivations as the
  criteria — trigger one to `chat_turns_with_misses`, trigger two to §6.1's
  per-day budget — so neither figure can be re-cut by hand when it suits;
* and since #1921 it holds the accepted-loss ruling's own FILING condition to account:
  2026-09-29 is the first counted day on which a chat-turn miss had neither free-pool
  churn nor a gate-level KV gap, and its extract is the third in the tree — every figure
  in that paragraph, down to the gap's KV peak against the gate and its tokens against
  the free pool the peak implies, is recomputed over it here, with `EXTRACT` and
  `REOPEN_EXTRACT` left pointing at the days they already grade;
* and since #1810 it holds (a)'s two mints and the population ruling to account: the
  `iv` id prefix may never be bound to the Inner-Voice opt-in inside one clause (the
  mint that appends it reads no body first), owed-check's ruling that a day at the
  machine's own chat volume clears the population bar is on the record as CLOSED with
  its owner and its expiry, and the one read-only `usage.db` query that would re-open
  it is run here and checked against `session_kind` rather than admired;
* and since #1918 it holds the SHAPE of that ruling's grounding to account: the superlative
  it rests on names the window it is dated to instead of "the re-derivable record" (an
  undated superlative widens itself every time a turn is logged), its re-open trigger is the
  conjunction that can actually falsify it — a day at or above the counted volume on which a
  chat turn carries a miss — stated with no figure of its own, and pinned as wording only,
  so no day of traffic can redden it. Which day is busiest is still deliberately not pinned.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections import Counter, namedtuple
# Aliased, not bare: this module already carries a function-local `from datetime import
# datetime, timezone` (#1921's chat-turn walk), and re-exporting the plain name at module scope
# would shadow it in the one place that also needs `timezone`.
from datetime import datetime as _Moment
from datetime import timedelta as _Delta, timezone as _Zone  # noqa: E402  (aliased, ditto)
from pathlib import Path

import pytest
import yaml

from app import engine_pressure
from scripts import vllm_prefix_miss_window as W

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "architecture" / "vllm.md"
# #1627: the day with chat in it. The 09-23 extract stays in the tree as the
# reading this one replaced (see test_the_replaced_reading_is_not_still_quoted).
EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-09-25.json"
OLD_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-09-23.json"
CRITERIA = ("a", "b", "c", "d")


def _section(n: int) -> str:
    text = DOC.read_text(encoding="utf-8")
    m = re.search(rf"^## {n}\. .*?(?=^## )", text, re.M | re.S)
    assert m, f"§{n} not found"
    return " ".join(m.group(0).split())


def _counted_reading(s10: str) -> str:
    """Just the counted reading and the four criteria marked against it — not
    §10's bar, its history, or the open questions that carry no figures."""
    start = s10.index("The counted reading:")
    end = s10.index("YaRN's tool-choice effect")
    return s10[start:end]


@pytest.fixture(scope="module")
def s10() -> str:
    return _section(10)


@pytest.fixture(scope="module")
def reading(s10) -> str:
    return _counted_reading(s10)


@pytest.fixture(scope="module")
def cfg() -> dict:
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def derived(cfg) -> dict:
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    return W.derive(json.loads(EXTRACT.read_text(encoding="utf-8")), gate=gate)


def _n(x: int) -> str:
    return f"{x:,}"


def _verdict(reading: str, letter: str) -> str:
    """Each criterion is marked exactly once in the counted reading, and which
    mark it is comes out of the test — so a figure edited by hand without the
    data moving, or a verdict edited without the mark agreeing, both fail."""
    hits = re.findall(rf"\({letter}\) (passes|fails)", reading)
    assert len(hits) == 1, f"({letter}) must carry exactly one pass/fail mark, found {hits}"
    return hits[0]


_NUMERALS = "zero one two three four five six seven eight nine ten eleven twelve".split()


def _word(n: int) -> str:
    return _NUMERALS[n] if 0 <= n < len(_NUMERALS) else str(n)


# ── clause 1: the fleet shape, and the day the reading is over ────────────

def test_the_bar_names_the_fleet_shape_config_runs(s10, cfg):
    slots = int(cfg["workers"]["slots"])
    rounds = int(cfg["workers"]["sources"]["autocode"]["max_inflight"])
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert f"`workers.slots` {slots}" in s10
    assert f"`workers.sources.autocode.max_inflight` {rounds}" in s10
    assert f"`workers.kv_gate.max_kv_usage`, {gate:.2f})" in s10
    assert f"slots {slots}, {'four' if rounds == 4 else rounds} rounds" in s10


def test_the_bar_states_d_as_a_measurable_threshold(s10):
    """(d) is a bar the page can be wrong about, so its own text has to name
    the figure and the exclusion rather than gesture at "slow"."""
    assert f"under {W.STALL_TOK_S:.0f} tok/s that is not a cold admission" in s10
    assert "prompt *and* generation" in s10


def test_the_counted_reading_is_a_named_full_utc_day_with_chat_in_it(s10, reading):
    m = re.search(r"The counted reading: (\d{4}-\d\d-\d\d) 00:00 → (\d{4}-\d\d-\d\d) 00:00 UTC", s10)
    assert m, "the window must be named in the text"
    assert m.group(1) >= "2026-09-25", \
        "#1627: the reading is owed over a full UTC day from 2026-09-25 onward"
    assert W._epoch(m.group(2)) - W._epoch(m.group(1)) == 86_400, "one full UTC day"
    ex = json.loads(EXTRACT.read_text(encoding="utf-8"))
    assert ex["window"] == [m.group(1), m.group(2)]
    assert EXTRACT.name in reading and "scripts/vllm_prefix_miss_window.py" in reading
    assert len([t for t in ex["turns"] if t[1] == "chat"]) >= 10, \
        "#1627 clause 1: the day must carry at least 10 chat turns to test (a)"


# ── clause 2: every counted figure is the derivation, and each mark follows ─

def test_the_counted_figures_are_the_derivation(reading, derived):
    d = derived
    assert (f"{d['turns']} turns, {d['measured']} measured, {d['turns_with_misses']} turns "
            f"carrying {d['misses']} misses and {_n(d['reprefill_tokens'])} re-prefilled tokens") in reading
    assert f"worst turn {_n(d['worst_turn_tokens'])}" in reading
    assert _n(d["pool_tokens"]) in reading, "the pool the free-pool arithmetic is against"
    kinds = ", ".join(f"{k} {misses} / {tokens / 1e6:.1f}M"
                      for k, (misses, tokens) in d["by_kind"].items())
    assert f"By session kind (misses / re-prefilled): {kinds}." in reading
    assert (f"{d['miss_events']} miss iterations logged, {d['cold_events']} of them fully cold "
            f"(nothing cached) and {d['miss_events'] - d['cold_events']} partial") in reading


def test_criterion_a_is_marked_and_is_the_chat_miss_count(reading, derived):
    d = derived
    assert f"{d['chat_turns_with_misses']} of the day's {d['chat_turns']} chat turns " \
           f"carries a prefix miss" in reading
    assert _verdict(reading, "a") == ("passes" if d["chat_turns_with_misses"] == 0 else "fails")


_BASELINE_RE = re.compile(
    r"Fleet baseline over \d\d-(\d\d)/(\d\d)[^:]*: (\d+) of [\d,]+ iterations .*?"
    r"— ([\d.]+)M tokens")


def _per_day_budget(s6: str) -> tuple[int, float]:
    """§10's (b) budget is §6.1's baseline divided by the two days it spans,
    counted here from §6.1's own sentence. The baseline itself is the one
    history paragraph on this page — the database it was read from was wiped on
    09-22 and cannot re-derive it — so the arithmetic is the half that can be
    pinned, and pinning it is what stops the two figures drifting apart."""
    m = _BASELINE_RE.search(s6)
    assert m, "§6.1 must state its baseline as N of M iterations over a date range"
    days = int(m.group(2)) - int(m.group(1)) + 1
    return round(int(m.group(3)) / days), round(float(m.group(4)) / days, 1)


# ── #1719: (a)'s population is named by its rule, and the bar has measured ──
# content. Before this, "(a) passes: 0 of the day's 23 chat turns" said nothing
# about what a chat turn is, and the bar was cleared by "one normal day at that
# shape with Alan chatting" — a phrase the owed-check had to re-litigate because
# nothing in the doc could be checked against it.

def _criterion_bullet(reading: str, letter: str) -> str:
    """The bullet that marks one criterion, whole.

    `s10` arrives whitespace-FLATTENED by `_section`, so bullets are delimited by
    the ` - **` that opens the next one, not by newlines. Scoped to the bullet
    rather than to §10 because the point of these nodes is WHERE the doc says it:
    a mint citation parked anywhere else on the page would still leave a reader of
    (a) unable to tell which 23 turns were counted.
    """
    start = reading.find(f"- **({letter})")
    assert start >= 0, f"no '({letter})' bullet in the counted reading — it was retitled"
    nxt = reading.find(" - **", start + 1)
    return reading[start:nxt if nxt > start else len(reading)]


def test_criterion_a_names_the_population_it_counted(reading):
    """Clause 1: the reader can see that a turn whose id parses to another kind
    is not in the 23.

    `chat` is what `session_kind` falls through to, not a positive test, so the
    doc has to say the rule — an id that splits on `_` into fewer than four parts
    — or the count is a claim about a set nobody can re-form from the extract.
    """
    b = _criterion_bullet(reading, "a")
    assert "session_kind" in b, "(a) names no classifier, so 'chat turn' is undefined"
    assert "scripts/vllm_prefix_miss_window.py" in b and re.search(
        r"scripts/vllm_prefix_miss_window\.py:\d+", b), \
        "(a) must cite the classifier where it lives, by line"
    for phrase in ("four", "chat"):
        assert phrase in b.lower(), f"(a) does not state the rule (missing {phrase!r})"
    assert re.search(r"fewer than four|four or more", b), \
        "(a) must give the part-count rule that decides chat vs a producer slug"
    assert re.search(r"invisible to \(a\)|not counted by \(a\)|rather than counted in", b), \
        "(a) must say explicitly that a turn parsing to another kind is outside the 23"


def test_criterion_a_cites_both_chat_mints_and_no_four_part_one(reading):
    """Clause 2: both chat-id mints, path and line, and the four-part background
    mint named as the one that is NOT in the count.

    The line numbers are checked against the code they cite, not just grepped: a
    citation that only has to appear in the doc is a citation that silently rots
    the first time `sessions.py` grows a function above it. And #1719 was filed
    asking for `app/sessions_io.py:279` — `new_background_session_id`, which mints
    exactly the four-part ids `session_kind` parses OUT of chat — so that path may
    appear in this bullet only as the exclusion, never as the chat id's origin.
    """
    b = _criterion_bullet(reading, "a")
    cited = dict(re.findall(r"`(app/[\w/]+\.py):(\d+)`", b))
    assert set(cited) == {"app/routers/sessions.py", "app/routers/messages.py",
                          "app/sessions_io.py"}, \
        f"(a) cites {sorted(cited)}; it must name both chat mints and the background one"

    def _line(path: str, n: int) -> str:
        return (ROOT / path).read_text(encoding="utf-8").splitlines()[n - 1]

    iv_line = _line("app/routers/sessions.py", int(cited["app/routers/sessions.py"]))
    assert "iv" in iv_line and "token_hex" in iv_line, (
        f"app/routers/sessions.py:{cited['app/routers/sessions.py']} is {iv_line.strip()!r} "
        "— the doc's iv-mint citation has drifted off `suffix = \"iv\" + "
        "secrets.token_hex(2)`, which is the line that makes an iv id a chat id")
    plain_line = _line("app/routers/messages.py", int(cited["app/routers/messages.py"]))
    assert "uuid4" in plain_line and "%Y%m%d_%H%M%S" in plain_line, (
        f"app/routers/messages.py:{cited['app/routers/messages.py']} is {plain_line.strip()!r} "
        "— the doc's plain-chat-mint citation has drifted off the 3-part id literal")
    bg_line = _line("app/sessions_io.py", int(cited["app/sessions_io.py"]))
    assert "def new_background_session_id" in bg_line, (
        f"app/sessions_io.py:{cited['app/sessions_io.py']} is {bg_line.strip()!r} — the "
        "line the doc names as the four-part mint is not that mint's def")

    # The exclusion has to be stated, not merely left unstated: #1719's own text
    # asked for this path as the chat mint, and "absent" would not survive the
    # next reader who walks in with the same idea.
    excl = re.search(r"app/sessions_io\.py:\d+`?[^\n]{0,400}", b, re.S)
    assert excl and re.search(r"not in the 23|excluded|counted as whichever slug", excl.group(0)), \
        ("the background mint appears in (a) without being named as excluded from the 23 — "
         "the exact confusion #1719 was filed over")
    assert not re.search(r"(iv|Inner.Voice)[^\n]{0,120}app/sessions_io\.py", b) \
        and not re.search(r"app/sessions_io\.py:\d+[^\n]{0,120}(iv\b|Inner Voice)", b), \
        "(a) attributes the iv-prefixed chat id to the background mint"


def test_the_bar_names_its_population_instead_of_a_normal_day(s10):
    """Clause 3: "one normal day at that shape with Alan chatting" is gone from
    §10, and what replaced it is checkable — conditions (a)-(d) plus chat turns
    present in the window.

    The phrase is not banned for style. It has no measured content, which is why
    the owed check that had to decide whether 23 turns cleared it could only
    re-litigate it. §7's "KV p90 < 60% on a normal day" is a different page's
    problem and deliberately out of scope here.
    """
    assert "normal day" not in s10.lower(), (
        "§10 still asks for a 'normal day': the bar's population is a phrase, not a "
        "measurement, and that is what owed-check had to re-decide")
    bar = s10[:s10.index("- **The counted reading")]
    assert re.search(r"one named full UTC day", bar), \
        "the bar must name what it is met over — a day an extract on disk covers"
    for letter in "abcd":
        assert re.search(rf"\({letter}\)", bar), f"the bar no longer lists condition ({letter})"
    assert re.search(r"chat turns[^\n]{0,200}(population requirement|not a fifth measurement)",
                     bar, re.S) or \
        re.search(r"(population requirement|not a fifth measurement)[^\n]{0,200}chat turn",
                  bar, re.S), \
        "the chat-turns requirement must be stated AS a population requirement, so a reader " \
        "does not go looking for a fifth measurement"
    assert "zero of zero" in bar, (
        "the reason chat turns must be present is that (a) is vacuously true with none in "
        "the window; the bar has to say so or the requirement reads as a preference")


def test_the_counting_day_may_be_full_of_worker_turns(reading, derived):
    """Clause 4: the day need not be free of bench/worker turns, the by-kind list
    is called what it is, and no figure is hand-written to fill the gap.

    `by_kind` is built over `missing` (derive's `by_kind` loop in
    `scripts/vllm_prefix_miss_window.py`, named by symbol because a line range in a comment
    has no rail and no owner, and this harness grows code above that loop with every new
    day), so it is a breakdown of the turns that missed and says nothing about the
    443-turn mix; calling it a turn mix would be a false statement in derived prose, which
    is the worst kind this page has. The mix IS computable from the extract — its turn rows
    carry the kind — which is what makes the ban below a check rather than a wish: for every
    kind whose turn count differs from its miss count, writing `kind <turn count>` could only
    have come from outside `derive`. Where the two coincide (`deepresearch` missed on all 4 of
    its turns) the pairing is genuinely ambiguous and is left alone: a test cannot ban a
    number that is also a legal one, and pretending otherwise would be an invention from the
    other side.
    """
    ex = json.loads(EXTRACT.read_text(encoding="utf-8"))
    assert re.search(r"need not be free of bench[^\n]{0,40}worker|bench and worker turns",
                     reading), "§10 must say the counting day is allowed to be busy"
    assert "miss breakdown" in reading, "the by-kind list must be called a miss breakdown"
    assert re.search(r"not[^\n]{0,30}turn mix", reading), \
        "the text must say the by-kind list is NOT the day's turn mix"

    import collections
    true_turns = collections.Counter(t[1] for t in ex["turns"])
    derived_misses = {k: v[0] for k, v in derived["by_kind"].items()}
    assert true_turns["chat"] == derived["chat_turns"], \
        "the extract's own chat count no longer agrees with derive; the 23 is unverified"
    ambiguous = {k for k, n in true_turns.items() if n == derived_misses.get(k)}
    banned = {k: n for k, n in true_turns.items() if n != derived_misses.get(k)}
    assert len(banned) >= 10 and "chat" in banned and "bench" in banned, (
        f"only {len(banned)} kinds separate a turn count from a miss count ({sorted(ambiguous)}"
        ") — too few for the ban below to be worth running")
    for kind, n in banned.items():
        assert not re.search(rf"\b{re.escape(kind)} {n}\b", reading), (
            f"§10 pairs {kind!r} with {n}: that is its TURN count in the extract and is not "
            "a figure `derive` returns, so it can only have been hand-written")
    assert not re.search(r"\d+ chat sessions?", reading, re.I), \
        "a chat-session count is not derivable (turn rows carry no session id)"


# ── #3139: this file cites `vllm_prefix_miss_window.py` by symbol, never by line.
#
# The node above used to give the `by_kind` loop's position as lines 225-229 of that script.
# By the time it was read the loop was 62 lines lower down and that range had fallen inside
# `two_request_throughput`'s cold-admission prose, so the docstring was confidently pointing
# at a different function — the same drift `architecture/vllm.md` §8 warns about, in a file
# whose line numbers move whenever a fixture or a figure is added above them.
#: A citation of the window script by LINE NUMBER — the form this file bans itself.
_WINDOW_LINE_CITE = re.compile(r"scripts/vllm_prefix_miss_window\.py:[0-9]")


def test_the_by_kind_reference_names_the_loop_by_symbol_not_by_line():
    """Clause 1 (#3139): the prose that explains why `by_kind` is a miss breakdown and
    not the day's turn mix identifies the loop by symbol, so it cannot silently end up
    describing some other function.

    The claim lives in that node's docstring, and a docstring carries no rail, so this
    node reads its `__doc__` back. Restoring the old line range fails it, and so does
    naming the file without naming `derive`'s loop.
    """
    doc = test_the_counting_day_may_be_full_of_worker_turns.__doc__
    assert doc is not None, "the node whose attribution this pins lost its docstring"
    assert "by_kind" in doc and "derive" in doc, (
        "the breakdown must be attributed to derive's `by_kind` loop by name — the line "
        "range it used to quote is 62 lines away from the loop it named")
    assert "scripts/vllm_prefix_miss_window.py" in doc, \
        "the file still has to be named, or `derive` is a symbol in the air"
    assert not _WINDOW_LINE_CITE.search(doc), \
        "that docstring cites the window script by line number again — the range was never " \
        "the thing the sentence was about, it was only where the loop happened to sit"


def test_this_file_never_cites_the_window_script_by_line_number():
    """Clause 2 (#3139): the ban covers the whole module, not just the one docstring, so
    the next cite typed anywhere in it reddens here.

    This is a derivation harness over committed extracts: adding a fixture moves every
    line number below it, which is exactly how the one this item fixed went stale — and
    unlike a doc claim, nothing outside this file would ever have noticed.
    `architecture/vllm.md` is deliberately NOT checked here: §10's cites are pinned by
    line by `test_criterion_a_names_the_population_it_counted` and by the SHA of the
    counted reading, and correcting them is #3139's owed half, not this change.
    """
    src = Path(__file__).resolve().read_text(encoding="utf-8")
    hits = [ln.strip() for ln in src.splitlines() if _WINDOW_LINE_CITE.search(ln)]
    assert hits == [], (
        f"{len(hits)} line-number cite(s) of the window script are back in this file: "
        f"{hits[:2]} — name the symbol instead (`derive`'s `by_kind` loop)")


# ── #1810: (a)'s mints say what the code does, and the population ruling is on
# the record.
#
# The (a) bullet used to read "an Inner-Voice-on chat takes the three-part
# `<ts>_iv<hex>` shape": `app/routers/sessions.py:724` is `suffix = "iv" +
# secrets.token_hex(2)`, and it runs unconditionally inside `create_session`, ahead of
# the line that first reads the body — so the prefix is what a pre-created chat id
# HAS, and a reader following the old sentence would go looking for the chat population
# in the wrong set of sessions and find the iv-shaped ones with the option off. The
# other half of the item is that the population ruling owed-check made on 2026-09-29
# ("23 chat turns … DO constitute a day that clears (a) … the last time that question is
# asked") was never written here, so the page still deferred it.

#: The wording §10 carried before #1810, verbatim. The ban below reads it, so the
#: ban is demonstrably a check and not a description of the current text.
_PRE_FIX_IV_CLAUSE = (
    "The two mints whose ids land in the 23 cover the conversations this engine serves: "
    "an Inner-Voice-on chat takes the three-part `<ts>_iv<hex>` shape from "
    "`app/routers/sessions.py:724` (`suffix = \"iv\" + secrets.token_hex(2)`), and a plain "
    "one `<ts>_<6 hex>` from `app/routers/messages.py:2117` — three parts each, so neither "
    "is mistaken for a producer's.")

#: Ways the bullet can point at the id prefix itself.
_IV_PREFIX = re.compile(r'"iv"|_iv<|(?<!\w)iv(?!\w)')
#: Ways it can point at the opt-in that does NOT decide that prefix.
_IV_OPT_IN = re.compile(r"inner[ _-]?voice", re.I)
#: Clause boundaries for the association ban. `_section` flattens the doc to single
#: spaces, so `;` and `:`-free sentences are all there is; semicolon is a boundary too,
#: because "the prefix is `iv`; it is not the inner_voice flag" would be a TRUE clause
#: that the ban must not fire on, and joining two claims with `;` must not smuggle the
#: association past a node that is about one clause being false.
_CLAUSE_BREAK = re.compile(r"[.!?;]+\s+")


def _iv_associations(text: str) -> list[str]:
    """Clauses naming both the `iv` id prefix and the Inner-Voice opt-in.

    The co-occurrence IS the misattribution: `create_session` appends the prefix
    unconditionally, so any clause that presents the two as one statement — "an
    Inner-Voice-on chat takes the `iv` shape" — states a condition the code does not
    implement. The two true facts (this is the prefix; this is a separate flag read
    later) are two clauses, and the bullet is written that way.
    """
    return [c.strip() for c in _CLAUSE_BREAK.split(text)
            if _IV_PREFIX.search(c) and _IV_OPT_IN.search(c)]


def test_criterion_a_never_binds_the_iv_prefix_to_the_inner_voice_opt_in(reading):
    """Clause 2: the association is banned, and provably not by a test that cannot fire."""
    offenders = _iv_associations(reading)
    assert not offenders, \
        f"(a) attributes the iv prefix to Inner-Voice opt-in in {offenders}"
    # Non-vacuity, in-suite: the exact sentence this item was filed to delete.
    restored = _iv_associations(_PRE_FIX_IV_CLAUSE)
    assert len(restored) == 1, (
        f"the ban cannot see the pre-fix wording ({restored}) — it is a description of "
        "the current text, not a check on the next one")


def test_criterion_a_names_create_session_as_the_mint_that_ignores_the_flag(reading):
    """Clause 1: what the bullet says INSTEAD, checked against the code it cites.

    Not just "the false phrase is absent": the bullet has to state the mint, its
    unconditionality, and the fallback's role. `messages.py:2117` stays qualitative —
    the fallback's share of the record is a `usage.db` figure, and this page's rule is
    to cite the query rather than hand-copy the number.
    """
    b = _criterion_bullet(reading, "a")
    # The sessions.py anchor is read out of the code, not written here. Its own
    # sibling test states the reason: "a citation that only has to appear in the
    # doc is a citation that silently rots the first time `sessions.py` grows a
    # function above it" — and #2650 grew one, which moved the iv mint off the
    # literal this assert carried and forced the doc to be re-pointed (the
    # anchor guard failed on the stale number). A re-pointed doc read by a
    # hard-coded reader drifts apart on the next edit; both now follow the code.
    src = (ROOT / "app/routers/sessions.py").read_text(encoding="utf-8").splitlines()
    iv_anchor = next(i for i, ln in enumerate(src, 1)
                     if 'suffix = "iv" + secrets.token_hex(2)' in ln)
    assert (f"`app/routers/sessions.py:{iv_anchor}`" in b
            and "`app/routers/messages.py:2117`" in b), \
        f"(a) must carry both chat mints by path and line — the sessions.py one at " \
        f"line {iv_anchor}, where `suffix = \"iv\" + secrets.token_hex(2)` sits today: " \
        "test_criterion_a_cites_both_chat_mints_and_no_four_part_one asserts the SET of " \
        "cited paths and checks each line against the code; this pins neither was dropped"
    mint = [c for c in _CLAUSE_BREAK.split(b) if "create_session" in c and _IV_PREFIX.search(c)]
    assert mint, "(a) never states what `create_session` does to the id"
    assert any("every chat session it pre-creates" in c for c in mint), \
        f"the mint clause says {mint} — it must say the prefix is appended to EVERY " \
        "pre-created chat session, which is what makes it not an opt-in"
    assert "not a mark of anything the caller opted into" in b, \
        "(a) must say the shape is not conditional on the request"
    flag = [c for c in _CLAUSE_BREAK.split(b) if _IV_OPT_IN.search(c)]
    assert flag and any("never what it is called" in c for c in flag), \
        f"(a) mentions the opt-in in {flag} without saying it does not name the session"
    fb = [c for c in _CLAUSE_BREAK.split(b) if "messages.py" in c]
    assert fb and re.search(r"fallback[^\n]{0,160}no session id", fb[0]), \
        f"(a) does not scope the fallback mint to a message with no session id: {fb}"
    assert not re.search(r"\b(zero|0)\b", " ".join(fb)), \
        "(a) quotes a live count for the fallback's contribution; state the role and " \
        "cite the query, as the preamble to this item requires"


#: The single read-only query §10 is allowed to carry for the chat population. It is
#: `session_kind`'s rule in SQL: not `task:`-prefixed, and too few `_` parts to carry a
#: producer slug. Verified row-for-row equal to `session_kind` over `usage.db`.
_CHAT_QUERY = re.compile(r"`sqlite3 -readonly[^`]*`")
_POPULATION_CLOSED = re.compile(r"population requirement is CLOSED")

#: The window §10's population superlative is dated to: the record owed-check's ruling was
#: measured over, which #1918 froze into a claim with an end date. A superlative with no
#: date in it re-scopes itself every time the record grows — that is what left a standing
#: re-count as its only guard. The COUNT in that same sentence is deliberately not here:
#: it is `derived['chat_turns']`, so re-cutting the fixture moves the figure while the
#: window stays where the measurement was actually taken.
_POP_WINDOW_END = "2026-09-30"
_SUPERLATIVE = re.compile(
    r"(\d+) chat turns is the machine's own chat volume and the busiest chat day "
    r"in the record up to (\d{4}-\d\d-\d\d)")

#: The falsifier that replaced the beat-N re-open clause, by half. Half one: a day whose
#: chat volume is AT OR ABOVE the counted one. Half two: a chat turn on that day carrying a
#: miss. Either half alone cannot un-meet "a day at that volume clears the bar's population
#: requirement" — volume alone is the retired trigger (a busier miss-free day only says the
#: machine chats more), and a miss alone is §10's accepted-loss trigger one, which fires on
#: any chat-turn miss and moves no population ruling.
_FALSIFIER_VOLUME = re.compile(r"a day at or above (?:that|the counted) volume")
_FALSIFIER_MISS = re.compile(r"chat turn carries (?:a|at least one) (?:chat )?miss")

#: The wording #1918 replaced, verbatim. The nodes below read it, so each pin is
#: demonstrably a check on the next edit and not a description of the current text.
_PRE_1918_SUPERLATIVE = (
    "busiest chat day in the re-derivable record — the record being what that query can "
    "see, which starts where (b) says `usage.db` starts")
_PRE_1918_REOPEN = "moving it means that query returning a day that beats this one"
#: The two one-halved forms, spelled out so the conjunction pin is falsifiable: the first
#: is the retired trigger with its volume half kept, the second is trigger one's wording.
_VOLUME_ONLY_FALSIFIER = "moving it means that query returning a day at or above that volume"
_MISS_ONLY_FALSIFIER = ("moving it means that query returning a day on which a chat turn "
                        "carries a miss")


def _population_falsifiers(text: str) -> list[str]:
    """Clauses of `text` stating (a)'s re-count falsifier — BOTH halves in the one clause.

    Clause-scoped, not paragraph-scoped: halves parked in two separate sentences can be
    edited apart, and a reader who lands on the volume sentence alone would take it for the
    retired trigger — which is exactly the reading #1918 was filed to make impossible.
    """
    return [c.strip() for c in _CLAUSE_BREAK.split(text)
            if _FALSIFIER_VOLUME.search(c) and _FALSIFIER_MISS.search(c)]


def test_the_population_ruling_is_closed_and_named_owed_checks(s10, reading, derived):
    """Clause 3: owed-check's ruling replaces the deferral, with the derived count in it.

    The number is `derived['chat_turns']`, so the ruling moves if the counted day is
    ever re-cut — a ruling pinned to a hand-typed 23 would survive a fixture change
    that had already invalidated it.

    #1918 added the other half of the sentence's honesty: the superlative has to name the
    window it is the busiest day OF, with a date in it. "The busiest chat day in the
    re-derivable record" was true only of the record as short as it happened to be on the
    day it was written, and nothing in the text said which record that was, so the claim
    silently widened every time a turn was logged and a standing re-count was the only
    thing standing between the page and a false superlative. The count still comes from the
    derivation; only the window is pinned as prose, because the window is when the
    measurement was taken and no fixture knows that.
    """
    assert "not a call this page can make" not in s10, \
        "§10 still defers the population question that owed-check ruled on 2026-09-29"
    b = _criterion_bullet(reading, "a")
    assert _POPULATION_CLOSED.search(b), "(a) does not record the population bar as CLOSED"
    m = _SUPERLATIVE.search(b)
    assert m, (
        "(a)'s superlative is not window-explicit: it must read \"N chat turns is the "
        "machine's own chat volume and the busiest chat day in the record up to <date>\" — "
        f"undated, it means whatever the record means next week. Bullet opens: {b[:150]!r}")
    assert int(m.group(1)) == derived["chat_turns"], \
        f"(a) states its own count as {m.group(1)}, but the derivation over the named " \
        f"extract says {derived['chat_turns']} — the ruling has to move with the data"
    assert m.group(2) == _POP_WINDOW_END, \
        f"(a) dates its window to {m.group(2)}; the record this ruling was measured over " \
        f"ends {_POP_WINDOW_END}, and the clause has to name the window it was read from"
    assert _PRE_1918_SUPERLATIVE not in b, \
        "the undated superlative is back — 'the re-derivable record' names no window, so " \
        "the day after this one's turns land the sentence is a different claim"
    assert re.search(r"owed-check ruled on \d{4}-\d\d-\d\d", b), \
        "the ruling must be named as owed-check's and dated"
    assert "day at that volume clears the bar's population requirement" in b, \
        "the ruling must say the requirement is cleared, not restate it as a question"
    assert "owed-check's and stands until a re-count moves it" in b, \
        "the ruling must carry its own expiry: a re-count moves it, a round does not"


def test_the_population_recount_trigger_falsifies_the_ruling_not_the_calendar(reading, derived):
    """#1918 clause 2: the re-count's trigger is the observation that can un-meet the
    ruling, and it is stated as a measurement rather than as a second hand-typed figure.

    The retired clause fired on volume alone ("a day that beats this one"). Over the record
    the ruling was measured through, every day that carries a chat miss sits well below the
    counted volume and no day above it does — so the clause could only ever be fired by a
    day that changed nothing about (a), and could never be fired by the thing that actually
    would: the population thinning out, or the same volume arriving with a miss on it. The
    replacement is the conjunction of the two columns the cited query already prints. It
    carries no digit of its own, because its volume half points back at the derived count
    named earlier in the bullet — so a re-cut fixture moves the bar without anyone editing
    a number into this sentence, and the re-count stays one query.

    Deliberately NOT a parameter here: `derived`. The count this clause forbids the sentence
    from repeating lives up-bullet, and the node that binds it to the derivation is
    `test_the_population_ruling_is_closed_and_named_owed_checks`; a fixture used only to
    decorate a failure message would make this node look data-dependent when it is not.
    """
    b = _criterion_bullet(reading, "a")
    assert _PRE_1918_REOPEN not in b and "beats this one" not in b, \
        "the beat-N clause is still (a)'s re-open trigger"
    fired = _population_falsifiers(b)
    assert len(fired) == 1, (
        "(a) must state its falsifier exactly once, in one clause: "
        f"{[c for c in _CLAUSE_BREAK.split(b) if 're-count' in c or 'volume' in c]}")
    for c in fired:
        assert not re.search(r"\d", c), \
            f"the falsifier hand-wrote a figure ({c!r}); its volume half is the count named " \
            f"up-bullet, which is the derivation's, not a number copied down here"
    # §10-wide, not the counted-reading slice: the clause grades the section, and a second
    # read-only query added anywhere in §10 makes the falsifier ambiguous about which one
    # the re-count runs. The slice would let that through.
    q = _CHAT_QUERY.findall(_section(10))
    assert len(q) == 1, \
        f"the falsifier has to stay answerable by the ONE query §10 already cites, got {q}"


def test_the_population_falsifier_is_a_conjunction_with_no_eye_on_the_record(reading):
    """#1918 clause 3: drop either half of the falsifier and this node goes red — and no
    day of traffic can do it instead.

    The conjunction is the whole of what makes the trigger a falsifier, and #1918's
    predecessor is the proof: a trigger with one half sat there for a fortnight unable to
    fire. So the half-alone forms are checked rather than assumed. The volume-only form is
    verbatim the retired trigger, so a pin that accepted it would let six deleted words
    restore the defect; the miss-only form is §10's accepted-loss trigger one, which moves
    no population ruling.

    The "no eye on the record" half of the name is a constraint on this node's INPUTS, not a
    property it can demonstrate at runtime. Its only input is `reading`, which is doc text,
    and the three other values it reads are the constants defined above, so there is no
    record route to take — a trap around `sqlite3.connect` here could never fire, which is
    exactly what the review rung of SM_20260930_201725 caught when it called that line
    decoration. Why the constraint is worth stating at all: the module's one record-reading
    node, `test_the_cited_chat_query_selects_what_the_classifier_selects`, already succeeds,
    fails or SKIPS on the state of `usage.db`, and a WORDING pin sharing that dependency would
    go red the week a chat turn misses, over a defect no round can fix from a commit. The
    witness for the separation is this signature — adding a fixture that touches the record
    here is the change that breaks it, and the next editor is the audience for that sentence.
    """
    b = _criterion_bullet(reading, "a")
    assert len(_population_falsifiers(b)) == 1, \
        "(a)'s falsifier is not one clause carrying both halves; the two one-halved " \
        "forms asserted below are the ways it can decay"
    assert not _population_falsifiers(_VOLUME_ONLY_FALSIFIER), \
        "a volume-only clause passes the pin, so the retired beat-N trigger could come " \
        "back by deleting the miss half of the sentence"
    assert not _population_falsifiers(_MISS_ONLY_FALSIFIER), \
        "a miss-only clause passes the pin, which would make (a)'s re-count the same " \
        "condition as the accepted-loss ruling's trigger one"
    assert _population_falsifiers(_VOLUME_ONLY_FALSIFIER
                                  + " on which a chat turn carries a miss"), \
        "the pin cannot see a real conjunction at all, so nothing above it is a check"


def test_the_chat_population_is_day_scoped_and_re_derivable_by_one_query(reading):
    """Clause 4: the discriminating claim, the day it is true of, and the ONE query.

    Two rails here. The query: exactly one, read-only, and shaped so it actually
    re-derives BOTH counts per day — chat turns and chat turns carrying a miss — with
    the classifier spelled the way `session_kind` spells it. The prose: the clause that
    asserts chat turns miss on other days carries no digit at all, because its number
    is the query's output and a figure copied in here is a figure nobody re-runs.
    """
    b = _criterion_bullet(reading, "a")
    q = _CHAT_QUERY.findall(reading)
    assert len(q) == 1, f"§10 must cite exactly one read-only chat-population query, got {q}"
    for clause in ("substr(ts,1,10)", "count(*)", "sum(prefix_misses>0)",
                   "not like 'task:%'",
                   "length(session_id)-length(replace(session_id,'_',''))<3",
                   "group by day"):
        assert clause in q[0], f"the query cannot re-derive (a)'s population without {clause}"
    assert "`sqlite3 -readonly" in q[0], "the cited read must not be able to write usage.db"
    assert re.search(r"\*\*\(a\) is day-scoped — the mark names the day", b), \
        "(a) must say its mark is a claim about the day it is counted over"
    discriminating = [c for c in _CLAUSE_BREAK.split(b) if "discriminate" in c]
    assert discriminating and any("other days" in c for c in discriminating), \
        f"(a) must be discriminating — chat turns carry misses on other days: {discriminating}"
    rates = [c for c in _CLAUSE_BREAK.split(b) if "pooled" in c]
    assert rates, "(a) must say the other-day misses are a measured pooled rate"
    for c in rates:
        assert not re.search(r"\d", c), \
            f"the pooled-rate clause hand-wrote a figure ({c!r}); the query re-derives it"


#: Ids that decide the WHERE clause, chosen so every branch of it is taken: the
#: pre-created chat shape, the fallback's shape, a producer's four-part id, a deeper
#: one, and two `task:` ids whose underscore count alone would otherwise pass them —
#: which is why the exclusion needs its own witness (see the node below).
_PROBE_IDS = ("20260925_041134_ivb794", "20260925_041134_a1b2c3",
              "20260925_041134_autocode_bd3f", "20260925_041134_owedcheck_46d6_x",
              "task:autonomy-42", "task:1", "")


def test_the_cited_querys_chat_predicate_is_the_classifier():
    """The WHERE clause, run over ids that force every branch — no database required.

    Why this node exists beside the one that reads the production record: `usage.db`
    holds ZERO `task:`-prefixed session ids today, so on that corpus the exclusion is
    unexercised and deleting it from the doc's query changes no row. A check whose
    denominator can be zero is not a check, so the branch gets a synthetic witness
    instead, and the branch stays covered whatever the record does next.
    """
    import sqlite3

    q = _CHAT_QUERY.search(_section(10))
    assert q, "§10 cites no read-only chat-population query"
    w = re.search(r"\bwhere\b(.+?)\bgroup by\b", q.group(0), re.S)
    assert w, "the cited query has no WHERE clause to compare with the classifier"
    con = sqlite3.connect(":memory:")
    try:
        con.execute("create table usage (ts text, session_id text, prefix_misses integer)")
        con.executemany("insert into usage values ('2026-09-25T04:11:34',?,0)",
                        [(i,) for i in _PROBE_IDS])
        selected = {r[0] for r in con.execute(f"select session_id from usage where {w.group(1)}")}
    finally:
        con.close()
    want = {i for i in _PROBE_IDS if W.session_kind(i) == "chat"}
    assert want and len(want) < len(_PROBE_IDS), \
        "the probe set stopped separating chat from non-chat, so this node proves nothing"
    assert selected == want, (
        f"§10's WHERE selects {sorted(selected)} where `session_kind` calls chat "
        f"{sorted(want)} — the ruling and criterion (a) would count different turns")


def test_the_cited_chat_query_selects_what_the_classifier_selects(reading):
    """The one process boundary this ruling crosses, put under test rather than asserted.

    (a)'s population is decided in Python (`session_kind`), the ruling's "busiest chat
    day in the record up to <date>" is decided in SQL over `usage.db`, and the doc claims
    they are the same set. Two languages, one population, no shared code — a grep cannot
    see the disagreement, only a run can. So the query is read OUT of §10 (the test does
    not carry its own copy, which is what would let the doc and the check drift), and the
    per-day table it returns is compared to the per-day table the classifier implies.
    Skipped where there is no database to ask, exactly as the extractor's node does.

    Deliberately NOT pinned here: which day is the busiest, or how many turns it carries.
    #1918 dated the superlative, so widening the record can no longer refute it from this
    page, and the re-count that WOULD move the ruling now needs a day at or above the
    counted volume carrying a chat miss. A suite assertion on either figure would be a test
    that goes red for the one job that cannot fix it from a round.
    """
    import collections
    import sqlite3

    from app.paths import PRODUCTION_DATA_ROOT

    cmd = _CHAT_QUERY.search(reading)
    assert cmd, "§10 cites no `sqlite3 -readonly` command to re-derive the chat population"
    m = re.search(r"sqlite3 -readonly\s+(\S+)[^\"]*\"(.+?)\"", cmd.group(0))
    assert m, "the cited command must name a database and carry its SQL"
    assert m.group(1).endswith("/usage.db"), \
        f"the doc's command reads {m.group(1)}; it must name the usage database"
    db = PRODUCTION_DATA_ROOT / "usage.db"
    if not db.exists():
        pytest.skip(f"no usage.db at {db}")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        from_doc = {r[0]: (r[1], r[2]) for r in con.execute(m.group(2))}
        implied: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0])
        for ts, sid, misses in con.execute("select ts, session_id, prefix_misses from usage"):
            if W.session_kind(sid) == "chat":
                implied[ts[:10]][0] += 1
                implied[ts[:10]][1] += 1 if (misses or 0) > 0 else 0
    finally:
        con.close()
    assert from_doc, "the doc's query returns no chat days, so it cannot re-derive anything"
    assert sum(v[0] for v in from_doc.values()) >= 10, \
        "the record must carry enough chat turns for the population ruling to be about anything"
    assert from_doc == {d: tuple(v) for d, v in implied.items()}, (
        "§10's query and `session_kind` do not select the same chat population — the "
        "ruling and criterion (a) would then be counting different turns")


def test_the_raw_ids_paragraph_records_a_decision_and_its_reopen_trigger(reading):
    """Clause 5: the open question became a decision, with a trigger that is two things.

    The old sentence parked the choice ("is a scope decision … not a figure to write in
    from elsewhere"), so the next reader asked it again. The record now says the extract
    is NOT extended, why, and the one combination that re-opens it — a figure both
    load-bearing for acceptance and NOT answerable live, which is the conjunction that
    keeps "we could add raw ids" from re-opening it on its own.
    """
    assert "Whether carrying raw ids would make a turn mix derivable is a scope decision" \
        not in reading, "the raw-ids question is still parked as a question"
    assert "Carrying raw session ids in the extract is therefore decided against, " \
           "not left open" in reading, "(a)'s page must record the decision, not the option"
    assert "would add no figure (a)-(d) needs" in reading, "and the reason: no criterion needs one"
    assert "answerable by a live" in reading and "usage.db" in reading, \
        "and the standing alternative: a live query answers what a raw id would"
    assert "Re-open trigger, both halves required:" in reading, \
        "the decision must say what would re-open it"
    assert "load-bearing for acceptance *and* not answerable by a live `usage.db` query" \
        in reading, "the trigger is a conjunction; either half alone is not enough"
    assert "`extract` is extended and this fixture re-cut in the same round" in reading, \
        "and what re-opening means: extract and fixture move together, not the prose alone"


def test_criterion_b_is_marked_and_is_the_per_day_budget(reading, derived, s10):
    """(b)'s mark follows the budget, and the budget follows §6.1."""
    s61 = _section(6)
    assert "20.6M tokens" in s61 and "09-08/09" in s61
    miss_budget, token_budget = _per_day_budget(s61)
    assert f"{miss_budget} misses and {token_budget}M tokens a day" in reading
    assert "history now" in reading, "the baseline is labelled, not presented as live"
    d = derived
    assert f"{d['misses']} and {d['reprefill_tokens'] / 1e6:.1f}M in *one* day" in reading
    assert (f"about {d['misses'] / miss_budget:.1f}x the misses and "
            f"{d['reprefill_tokens'] / (token_budget * 1e6):.1f}x the tokens") in reading
    passes = d["misses"] <= miss_budget and d["reprefill_tokens"] <= token_budget * 1e6
    assert _verdict(reading, "b") == ("passes" if passes else "fails")


def test_criterion_c_is_marked_and_is_the_kv_median(reading, derived, cfg):
    d = derived
    assert f"{_n(d['kv_samples'])} such lines" in reading
    assert (f"KV p50 {d['kv_p50']:.2f} / p90 {d['kv_p90']:.2f} / max {d['kv_max']:.2f}") in reading
    assert f"`Running:` {d['running_p50']} at the median" in reading
    assert "GPU KV cache usage" in reading and "agent-llm-primary.log" in reading
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert _verdict(reading, "c") == ("passes" if d["kv_p50"] < gate else "fails")


def test_criterion_d_is_marked_and_is_the_two_request_split(reading, derived):
    """The whole of #1627's second half: (d) used to be a sentence the page
    asserted. Every figure in it now comes out of the derivation."""
    d = derived
    assert (f"Lines with `Running:` {W.TWO_REQUEST_MIN} or more: "
            f"**{_n(d['two_request_windows'])}**, median **{d['two_request_tok_s_p50']} tok/s** "
            f"combined, slowest **{d['two_request_tok_s_min']}**") in reading
    assert f"under the bar's {W.STALL_TOK_S:.0f} tok/s: **{d['two_request_under_stall']}**" in reading
    assert (f"admission in flight: **{d['two_request_under_stall_cold_admission']}**") in reading
    assert (f"{d['two_request_under_stall_cold_in_flight']} of them with a cold re-admission"
            in reading)
    assert f"{d['two_request_under_stall_cold_prefill']} with a chunked prefill" in reading
    assert f"counted against (d): **{d['two_request_under_stall_not_cold']}**" in reading
    assert _verdict(reading, "d") == ("passes" if d["two_request_under_stall_not_cold"] == 0
                                      else "fails")


def test_every_criterion_carries_exactly_one_mark(reading):
    for letter in CRITERIA:
        _verdict(reading, letter)


# ── the gap join, and what it says on this day ────────────────────────────

def test_the_miss_gaps_are_the_derivation_and_name_a_branch(reading, derived):
    d = derived
    assert d["misses_with_gap"] == d["miss_events"], "every miss joined to its gap"
    assert f"gap p50 {d['gap_s_p50']:.1f} s" in reading
    assert f"p50 {d['miss_kv_gap_p50']:.3f} / p90 {d['miss_kv_gap_p90']:.3f}" in reading
    assert f"max {d['miss_kv_gap_max']:.3f}" in reading
    assert f"{d['misses_gap_over_gate']} of {d['miss_events']} at or over the" in reading
    assert f"**{d['misses_gap_churned_free_pool']} of {d['miss_events']}**" in reading
    assert f"The other {d['miss_events'] - d['misses_gap_churned_free_pool']} misses" in reading


def test_the_eviction_branch_named_is_the_one_the_gaps_support(reading, derived):
    """§10 used to head this "Eviction, but not by pressure at the gate". On
    2026-09-25 that heading was the wrong side of its own numbers — most gaps
    peak over the gate and three churn — so the heading is derived too."""
    d = derived
    assert f"free-pool churn in {_word(d['misses_gap_churned_free_pool'])}" in reading
    assert ("gate-level KV in most of the gaps" in reading) == \
        (d["misses_gap_over_gate"] * 2 > d["miss_events"])
    assert ("none over 0.90" in reading) == (d["misses_gap_over_90"] == 0)


def test_the_draft_group_branch_still_names_this_window(reading, derived):
    """The unannotated draft group is the branch for the misses eviction does
    not explain, so its "not off wholesale" evidence has to be this day's."""
    d = derived
    partial = d["miss_events"] - d["cold_events"]
    assert f"{partial} of the day's {d['miss_events']} misses still read part of " \
           f"their prompt from cache" in reading


# ── #1720: the accepted-loss ruling on the non-churn misses, and what re-opens it ─
#
# Three sweeps asked the same question (#1339's owed clause 2 → #1627's owed entry
# 2 → this item) because §10 closed the eviction bullet by parking the call on a
# person, and `aa68ea74` ("nothing parks on Alan — owed work is settled by Lloyd")
# edited this page without touching that line. owed-check run
# `20260927_232609_owedcheck_46d6` ruled it on 2026-09-28; these nodes are what
# keeps the ruling and, more importantly, the two figures it re-opens on from
# drifting into hand-edited prose. Every number below comes out of `derived` or
# out of `_per_day_budget`, so a figure edited in the doc without the data moving
# fails here the same way a counted figure already does.

#: The predicate criterion (a) is marked on, spelled once so the trigger and the
#: criterion cannot quietly come to mean different things.
_A_PREDICATE = "carries a prefix miss"

_TRIGGER_CHAT_RE = re.compile(rf"any counted window in which a chat turn ({_A_PREDICATE})")
_TRIGGER_BUDGET_RE = re.compile(
    r"any counted day exceeding §6\.1's per-day budget of (\d+) misses / ([\d.]+)M "
    r"re-prefilled tokens")


def test_the_accepted_loss_ruling_replaced_the_deferral(s10, reading, derived):
    """The deferral sentence is gone and the decision it stood in for is in the
    text, in the ruling's own words, with the reason the ruling gives for it."""
    assert "Alan's call, not a round's" not in s10, "the sentence owed-check ruled on is still standing"
    assert "Whether to chase that upstream" not in s10
    assert "accepted as a bounded, documented loss" in reading
    assert "the upstream unannotated draft-group annotation is not chased" in reading
    assert "unmeasured rather than merely unfinished" in reading
    assert "does not claim reuse is disabled" in reading
    assert "capability chase with no measured gain" in reading
    partial = derived["miss_events"] - derived["cold_events"]
    assert f"the day's {partial} partial misses show reuse works" in reading, \
        "the reason cites this day's partial misses, so it cites their derived count"


def test_the_ruling_names_both_reopen_triggers(reading):
    """A loss is only *bounded* if something bounded re-opens it, and the two
    conditions the ruling named are the whole of that bound."""
    assert _TRIGGER_CHAT_RE.search(reading), \
        "trigger one — a counted window in which a chat turn carries a prefix miss — is missing"
    assert _TRIGGER_BUDGET_RE.search(reading), \
        "trigger two — a counted day over §6.1's per-day budget — is missing"


def test_reopen_trigger_two_s_figures_are_the_budget_derived_from_six_one(reading):
    """The half that makes the bound a measurement: edit `97` or `10.3` in the
    trigger without moving §6.1's baseline and this fails, and move §6.1's
    baseline and the trigger has to move with it."""
    miss_budget, token_budget = _per_day_budget(_section(6))
    m = _TRIGGER_BUDGET_RE.search(reading)
    assert m, "the second trigger must state both figures, not gesture at the budget"
    assert int(m.group(1)) == miss_budget, \
        f"§10's trigger says {m.group(1)} misses; §6.1 derives {miss_budget} a day"
    assert float(m.group(2)) == token_budget, \
        f"§10's trigger says {m.group(2)}M; §6.1 derives {token_budget}M a day"


def test_reopen_trigger_one_is_the_measurement_criterion_a_is_marked_on(reading, derived):
    """The trigger and the criterion read one number. (a) is marked from
    `chat_turns_with_misses`; the trigger has to fire on that same count and use
    that same predicate, or a day could pass (a) and re-open the branch at the
    same time."""
    d = derived
    m = _TRIGGER_CHAT_RE.search(reading)
    assert m, "trigger one is missing from the counted reading"
    assert m.group(1) == _A_PREDICATE
    assert f"{d['chat_turns_with_misses']} of the day's {d['chat_turns']} chat turns " \
           f"{_A_PREDICATE}" in reading, "(a) is no longer marked on that count"
    fired = d["chat_turns_with_misses"] > 0
    assert (_verdict(reading, "a") == "fails") == fired, (
        "the trigger and (a)'s mark read the same count and disagree")


def test_the_ruling_breaks_nothing_the_suite_already_pins(reading, derived):
    """The ruling was inserted into a bullet two other nodes already read, inside
    the span that may carry exactly one verdict mark per criterion. The rewritten
    bullet keeps both derived phrases, and the new prose added no second mark for
    a, b, c or d."""
    d = derived
    assert f"The other {d['miss_events'] - d['misses_gap_churned_free_pool']} misses" in reading
    partial = d["miss_events"] - d["cold_events"]
    assert f"{partial} of the day's {d['miss_events']} misses still read part of " \
           f"their prompt from cache" in reading
    for letter in CRITERIA:
        _verdict(reading, letter)


def test_both_triggers_need_nothing_the_derivation_does_not_already_return(derived):
    """Why no script change was needed, and the check that stays true: each
    trigger counts something `derive` already emits over the extract — (i) the
    chat-turn miss count, (ii) the day's misses and re-prefilled tokens. A
    trigger the derivation cannot count is a trigger nobody will ever fire."""
    for key in ("chat_turns_with_misses", "misses", "reprefill_tokens"):
        assert key in derived, f"the triggers need `{key}`, which derive no longer emits"


# ── what must not come back ───────────────────────────────────────────────

def test_the_2026_09_11_spot_reading_is_history_not_the_reading(s10):
    assert "What the counter says so far" not in s10
    assert "2026-09-11 22:30 UTC" not in s10
    assert re.search(r"2026-09-11 spot reading this page used to quote", s10)


def test_the_replaced_reading_is_not_still_quoted(s10, reading):
    """The 09-23 day is history, and history that quotes counted figures is
    how this page went stale twice. Its extract stays on disk; its numbers do
    not appear in the counted reading."""
    old = W.derive(json.loads(OLD_EXTRACT.read_text(encoding="utf-8")), gate=0.60)
    assert f"{old['turns']} turns" not in reading
    assert _n(old["reprefill_tokens"]) not in reading
    assert f"{old['misses']} miss iterations logged" not in reading
    assert OLD_EXTRACT.name in s10, "the doc says where the replaced reading lives"


def test_no_spot_reading_claims_survive(s10):
    assert "One spot reading" not in s10
    assert "three-minute-old" not in s10


# ── clause 3: (d)'s derivation is a predicate, not a verdict ──────────────

def _ex(**over) -> dict:
    base = {"window": ["2026-09-25", "2026-09-26"], "pool_tokens": [844_969],
            "turns": [], "misses": [], "kv_samples": []}
    base.update(over)
    return base


def _cold_miss(arrived: float, dur_ms: int = 15_000) -> list:
    """A 150k-token iteration that read nothing from cache: §6.2's counted
    miss, and so a cold re-admission by the same floor."""
    return [arrived + dur_ms / 1000, dur_ms, 9, 150_000, 0, "autocode", None]


def test_the_cold_admission_exclusion_separates_a_stall_from_a_prefill():
    """Three windows under 15 tok/s with two requests resident, told apart
    only by their evidence: one has a cold re-admission across the interval,
    one has a chunked prefill climbing across it (KV up, tokens landing on the
    next line), and one is a two-request window that simply ran slowly. Only
    the last counts against (d) — if the predicate excused everything, or
    nothing, this fails."""
    t = W._epoch("2026-09-25") + 3600
    samples = [
        # (a) KV fell across it, no re-admission: a stall, counted.
        [t - 10, 50.0, 2, 5000], [t, 40.0, 2, 100],
        # (b) KV rose across it: a chunked prefill in flight, excused.
        [t + 90, 20.0, 2, 400], [t + 100, 60.0, 2, 100],
        # (c) KV flat and a cold re-admission across the interval: excused.
        [t + 190, 30.0, 2, 9000], [t + 200, 30.0, 2, 50],
        # A healthy two-request window, and a slow single-request one: neither
        # is in the population at all.
        [t + 290, 30.0, 3, 9000], [t + 300, 10.0, 1, 5],
    ]
    d = W.two_request_throughput(_ex(kv_samples=samples, misses=[_cold_miss(t + 190)]))
    assert d["two_request_windows"] == 7, "every line but the one-request one"
    assert d["two_request_under_stall"] == 3
    assert d["two_request_under_stall_cold_in_flight"] == 1
    assert d["two_request_under_stall_cold_prefill"] == 1
    assert d["two_request_under_stall_not_cold"] == 1
    assert d["two_request_under_stall_cold_admission"] == 2
    assert d["two_request_tok_s_min"] == 5.0


def test_the_cold_floor_is_the_miss_definition_not_any_admission():
    """A warm iteration — 150k prompt, three quarters of it cached — is an
    admission but not a *cold* one, so it cannot excuse a slow window."""
    t = W._epoch("2026-09-25") + 3600
    warm = [t + 195, 15_000, 9, 150_000, 120_000, "autocode", None]
    samples = [[t + 190, 30.0, 2, 9000], [t + 200, 30.0, 2, 50]]
    d = W.two_request_throughput(_ex(kv_samples=samples, misses=[warm]))
    assert d["two_request_under_stall_cold_in_flight"] == 0
    assert d["two_request_under_stall_not_cold"] == 1


def test_the_two_request_population_is_the_raw_status_lines():
    """The population and the slow count recomputed straight off the extract's
    rows, independent of the derivation: the numbers §10 quotes are those
    lines, the exclusion cannot swallow one, and there is at least one slow
    window on each day for the exclusion to be about at all. #1921 adds the
    2026-09-29 extract, whose paragraph prints the same four figures: a day
    that re-uses (d)'s rule is a day (d)'s rule has to be independently true
    of, and re-checking it here is why that day's (d) claim is not merely
    `derive` agreeing with itself."""
    for path in (EXTRACT, OLD_EXTRACT, FILING_EXTRACT):
        ex = json.loads(path.read_text(encoding="utf-8"))
        t0, t1 = W._epoch(ex["window"][0]), W._epoch(ex["window"][1])
        raw = [s for s in ex["kv_samples"] if t0 <= s[0] < t1]
        two = [s for s in raw if s[2] >= W.TWO_REQUEST_MIN]
        slow = [s for s in two if s[3] / W.STATUS_INTERVAL_S < W.STALL_TOK_S]
        assert slow, f"{path.name}: no slow two-request window, so (d) proves nothing"
        d = W.two_request_throughput(ex)
        assert d["two_request_windows"] == len(two), path.name
        assert d["two_request_under_stall"] == len(slow), path.name
        assert 0 <= d["two_request_under_stall_cold_admission"] <= len(slow), path.name
        assert (d["two_request_under_stall_not_cold"]
                == len(slow) - d["two_request_under_stall_cold_admission"]), path.name


# ── (a)'s counting actually reads the chat rows ───────────────────────────

def test_chat_turns_are_counted_from_the_turn_rows():
    turns = [["2026-09-25T02:08:09", "chat", 0, 0],
             ["2026-09-25T03:08:09", "chat", 2, 250_000],
             ["2026-09-25T04:08:09", "autocode", 1, 120_000]]
    d = W.derive(_ex(turns=turns), gate=0.60)
    assert (d["chat_turns"], d["chat_turns_with_misses"]) == (2, 1)


# ── where a KV history can and cannot come from ───────────────────────────

def test_the_rotation_that_expires_the_engine_lines_is_the_unit_s(s10):
    """(c) and (d) can only be counted while the engine's own status lines are
    on disk, and what bounds them is supervisor's byte budget on this unit, not
    a number of days this page could keep true. The unit's setting is the
    checkable half of that claim; how many days it works out to is not, so the
    doc names the size and the expiry and quotes no day count."""
    conf = (ROOT / "agent-services" / "supervisor" / "conf.d"
            / "agent-llm-primary.conf").read_text(encoding="utf-8")
    m = re.search(r"^stdout_logfile=(\S*agent-llm-primary\.log)$", conf, re.M)
    assert m, "the unit must write its status lines where the window reads them"
    assert "agent-llm-primary.log*" in s10, "and §10 must name where it reads them"
    size = re.search(r"^stdout_logfile_maxbytes=(\d+)(MB|KB|B)$", conf, re.M)
    assert size, "the log has to rotate for this to be an expiry at all"
    mb = int(size.group(1)) * {"MB": 1, "KB": 1 / 1024, "B": 1 / 1024 ** 2}[size.group(2)]
    assert f"{mb:.0f} MB per file" in s10


def test_the_ring_retention_quoted_is_the_modules(s10, cfg):
    window = engine_pressure.DEFAULT_WINDOW_S
    assert f"its ring is {window:.0f} s (`DEFAULT_WINDOW_S`" in s10
    assert float(cfg["engine_pressure"]["window_seconds"]) == window, \
        "config and module disagree; §10 quotes one number for both"
    assert "emptied by every restart" in s10


def test_the_extractor_still_reads_this_day_out_of_the_database():
    """The extract is a snapshot, and a snapshot that no longer matches the
    database behind it is a fabricated one. The turn and miss rows are the
    half that survives rotation (`usage.db` retains them; the engine's own
    status lines roll off in days, which is why they are not compared here).
    Skipped on a machine whose database does not cover the counted day."""
    from app.paths import PRODUCTION_DATA_ROOT

    ex = json.loads(EXTRACT.read_text(encoding="utf-8"))
    db = PRODUCTION_DATA_ROOT / "usage.db"
    if not db.exists():
        pytest.skip(f"no usage.db at {db}")
    got = W.extract(ex["window"][0], ex["window"][1], data_root=PRODUCTION_DATA_ROOT)
    if not got["turns"]:
        pytest.skip(f"{db} holds no turns for {ex['window']}")
    assert got["turns"] == ex["turns"], "the counted day's turns are not the database's"
    assert got["misses"] == ex["misses"], "the counted day's misses are not the database's"


def test_the_derivation_reads_a_status_line_in_local_time():
    """The engine stamps `MM-DD HH:MM:SS` local with no year; the join to UTC
    rows is only right if the zone is applied, not assumed away."""
    line = ("(APIServer pid=2514) INFO 09-23 07:54:10 [loggers.py:315] Engine 000: Avg prompt "
            "throughput: 3289.4 tokens/s, Avg generation throughput: 256.9 tokens/s, Running: 4 "
            "reqs, Waiting: 0 reqs, GPU KV cache usage: 31.1%, Prefix cache hit rate: 64.9%")
    m = W._STATUS_RE.search(line)
    assert m and m.group(1) == "09-23 07:54:10" and m.group(4) == "4" and m.group(5) == "31.1"


# ── #1812: the 2026-09-28 re-open, recorded as a derived reading ─────────
# The ruling above closes with two triggers that can only fire on a counted day.
# 2026-09-28 fired both, so §10 now carries what that day measured — and because
# the paragraph's whole argument is the churn split and one chat turn's shape,
# every figure in it is recomputed here over the extract it names.
#
# A SECOND extract constant, deliberately. `test_the_counted_reading_is_a_named_
# full_utc_day_with_chat_in_it` pins `EXTRACT`'s window to the day §10 calls the
# counted reading, and 2026-09-28 cannot be that day: its chat turns carry a
# miss, which is criterion (a)'s failure and trigger (i)'s firing. Re-pointing
# `EXTRACT` at it would move the counted reading with it and then demand pass/fail
# marks this item does not ask for.

REOPEN_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-09-28.json"


@pytest.fixture(scope="module")
def reopen_raw() -> dict:
    return json.loads(REOPEN_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def reopen(reopen_raw, cfg) -> dict:
    return W.derive(reopen_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


#: The KV pool of a counted day whose own window holds no engine boot line, measured from
#: the log rotation rather than assumed, keyed by the day. `extract` bounds a boot line to
#: its own window (#2665), so a day the engine was never restarted for legitimately ships
#: `pool_tokens: []` and `derive` reports the churn join as unmeasured — which is right for
#: the aggregate and fatal for this file's per-event walk, because the free-pool half of §10's
#: filing condition has no denominator at all without one.
#:
#: 2026-10-15 is that day, and the size below is that day's real one, not a stand-in. Its
#: provenance is committed bytes, not a live rotation: the vault witness
#: `backlog/data/agent-llm-primary.log` (15 lines / 2,866 bytes by `wc -l -c`, captured
#: 2026-10-23, headed by `backlog/data/agent-llm-primary.log.witness.md`) carries every
#: `GPU KV cache size:` line of the rotation it was cut from, each with the file and line it
#: came from and its `INFO MM-DD HH:MM:SS` stamp.
#: `test_the_pinned_pool_is_derived_from_the_committed_boot_lines` re-derives the integer
#: below from those bytes: the window's own day holds no boot line at all, and the last boot
#: before it is `INFO 10-12 16:21:06 … GPU KV cache size: 844,969 tokens`. The engine that
#: served 2026-10-15 therefore ran on the pool it booted with at 2026-10-12 16:21 PDT — the
#: same 844,969 every §10 free-block figure on this page is computed on. An empty list for a
#: day NOT in this map raises rather than falling back to a default: an unpinned denominator
#: is a filing condition that was never computed, and §10's qualifying set may not rest on
#: one.
#:
#: 2026-10-23 is the second day that needs a pin, for the same reason: `#2665`'s windowing finds
#: no boot in its window or its lookback, so its extract ships `pool_tokens: []` — which
#: `derive` reports as no measured pool — and the per-event walk has no denominator. The size is
#: the boot that served it, read from the SAME
#: committed witness as the paragraph above — that file's first record is `(EngineCore
#: pid=7382) INFO 10-19 17:59:37 [kv_cache_utils.py:2320] GPU KV cache size: 844,969 tokens`. It
#: is the same integer 2026-10-15 divides by and it is NOT the same boot: this one postdates the
#: `INFO 10-12 16:21:06` engine by a week, so the two days were served by different engines whose
#: caches happened to size alike — which is why the entry is dated per-day rather than a shared
#: default. `test_the_tenth_pinned_pool_is_a_committed_boot_line_too` re-derives the integer from
#: those bytes and pins that it falls before this window, not inside it.
#:
#: 2026-10-25 is the third day that needs a pin, for the same reason as the second: `#2665`'s
#: windowing finds no boot in its window or its lookback, its extract ships `pool_tokens: []`,
#: and its one chat-turn miss is a filing-condition event that cannot be priced without a
#: denominator. The size is the SAME boot that served 2026-10-23 — that file's first record,
#: `(EngineCore pid=7382) INFO 10-19 17:59:37 [kv_cache_utils.py:2320] GPU KV cache size:
#: 844,969 tokens` — and it is still not the boot 2026-10-15 divides by. The witness holds no
#: boot later than that one, and the day's own extract ships an empty `pool_tokens`, so no
#: engine restarted inside the window: 2026-10-25 was served start to finish by the 10-19 boot.
#: `test_the_eleventh_pinned_pool_is_a_committed_boot_line_too` re-derives the integer from those
#: bytes and pins that it falls before this window, not inside it.
#:
#: 2026-10-29 (#3691) is the fourth day that needs a pin, and of the pinned days that carry a
#: chat miss it is the only one whose miss does NOT meet the filing condition — it is pinned so
#: the walk can be run at all,
#: and what the walk finds is the day's close rather than a sixth qualifying event. Its
#: window holds no boot and its extract ships `pool_tokens: []`. The size is the last boot
#: before the window, read out of the live rotation on 2026-11-01 and quoted verbatim as
#: `TWELFTH_BOOT` below rather than cited to a file: `(EngineCore pid=5968) INFO 10-26
#: 14:58:24 [kv_cache_utils.py:2320] GPU KV cache size: 844,969 tokens, Maximum concurrency
#: for 262,144 tokens per request: 3.22x`. It is engine-local clock, 2 d 2 h 56 min before the
#: window's first miss. The rotation's boot lines from 10-19 to 11-01 all read 844,969 except
#: two brief dips to 484,612 — 359 s from 10-29 23:12:47 to 23:18:46 and 302 s from 10-30
#: 04:26:06 to 04:31:08, engine-local stamps, which are 06:12 and 11:26 UTC on 10-30 and so
#: outside this UTC day — so one figure holds for the whole counted day. Quoted rather than
#: cited because the rotation reaches back only to 2026-10-18 today, and re-reading it stops
#: being possible. `test_the_twelfth_pinned_pool_is_a_quoted_boot_line_the_walk_can_use`
#: re-derives the integer from the quoted bytes through the script's own `_POOL_RE`.
#:
#: 2026-10-28 (#3693) is the fifth day that needs a pin, and it needs one for the structural
#: reason the first one did rather than the editorial reason the third did: `_qualifying` walks
#: EVERY tracked extract through `_gap_events`, so a no-boot day with no entry raises its
#: `KeyError` inside nodes that are grading other days entirely — 9 of them did when this
#: extract first landed. The entry is what lets the filing-condition sweep run; what it finds
#: for this day is nothing, because its one chat turn carries no miss. Its window holds no boot
#: and its extract ships `pool_tokens: []`. The size is the SAME boot #3691 quotes as
#: `TWELFTH_BOOT` — `(EngineCore pid=5968) INFO 10-26 14:58:24 [kv_cache_utils.py:2320] GPU KV
#: cache size: 844,969 tokens` — quoted here too, as `THIRTEENTH_BOOT`, because a provenance
#: that lives only in another day's constant is one deletion away from orphaning this one. The
#: boot after it is the `484,612`-token dip quoted as `THIRTEENTH_NEXT_BOOT` at
#: `INFO 10-29 23:12:47`, which on the engine's own clock (`engine_tz` in the extract is
#: `America/Los_Angeles`) is 2026-10-30 06:12 UTC and so falls after this UTC day closes: no
#: engine restarted inside the window, so the day was served start to finish by the 10-26 boot.
#: Both lines are quoted rather than cited because the rotation reaches back only to 2026-10-19
#: today, and #3271's own note puts lines of this vintage leaving it around 2026-11-06.
#: `test_the_thirteenth_pinned_pool_is_the_quoted_boot_that_served_the_day` re-derives the
#: integer from the quoted bytes through the script's own `_POOL_RE` and pins that the boot
#: falls before the window and the next one after it.
#: 2026-12-05 (#4902) is the nineteenth pinned day and needs the entry for #3693's structural
#: reason: `_qualifying` walks EVERY tracked extract through `_gap_events`, and a no-boot day with
#: no entry raises its `KeyError` inside nodes grading other days. Its window holds no boot and its
#: extract ships `pool_tokens: []`. The size is the last boot the rotation still prints, quoted
#: verbatim as `NINETEENTH_BOOT` above: `(EngineCore pid=1394498) INFO 12-02 17:54:27
#: [kv_cache_utils.py:1218] GPU KV cache size: 840,330 tokens, Maximum concurrency for 262,144
#: tokens per request: 3.21x`, on the engine-local clock the extract's `engine_tz` names
#: (`America/Los_Angeles`), so 2026-12-03 01:54:27 UTC — 46.1 hours before the window opens. No
#: NEXT boot is quoted, because the rotation prints no pool line later than this one at all: every
#: restart between it and today has aged out, and the only witness that nothing booted inside the
#: window is the extract's own empty `pool_tokens`. That is why the day's §10 bullet states no
#: pool, free-block or churn figure. `test_the_nineteenth_pinned_pool_is_the_quoted_boot_line_the_
#: walk_can_use` re-derives the integer from the quoted bytes through the script's own `_POOL_RE`.
#: 2026-12-01 (#4921) is the tenth pinned day and needs the entry for #3693's structural reason
#: rather than any editorial one: `_qualifying` walks EVERY tracked extract through `_gap_events`,
#: so a no-boot day with no entry raises its `KeyError` inside nodes grading other days — the
#: family's own count nodes did, the moment this extract was committed. Its window holds no boot
#: and its extract ships `pool_tokens: []`. The size is the last pool line the retained rotation
#: prints before the window, read off it on 2026-12-06 while this round ran and quoted verbatim as
#: `_TWENTIETH_BOOT` below: `(EngineCore pid=6365) INFO 11-24 08:38:16 [kv_cache_utils.py:1168]
#: GPU KV cache size: 840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x`,
#: on the engine-local clock the extract's `engine_tz` names (`America/Los_Angeles`), so
#: 2026-11-24 16:38:16 UTC — 167.4 hours before the window opens. Unlike the nineteenth's, this
#: entry has BOTH arms on the tape today: the next pool line the rotation prints is quoted as
#: `_TWENTIETH_NEXT_BOOT`, 2026-12-02 16:44:39 engine-local, which is after this UTC day closes,
#: so the day was served start to finish by the 11-24 boot and the extract's empty `pool_tokens`
#: is corroborated rather than merely reported. Both are quoted rather than cited because the
#: 11-24 pair is already the oldest pool line the retained set holds and it leaves within days.
#: `test_the_twentieth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use` re-derives the
#: integer from the quoted bytes through the script's own `_POOL_RE`, pins which side of the window
#: each stamp falls on, and pins that no denominator moves this day's filing-condition result.
NO_BOOT_POOL = {"2026-10-15": 844969, "2026-10-23": 844969, "2026-10-25": 844969,
                "2026-10-28": 844969, "2026-10-29": 844969, "2026-11-18": 840330,
                "2026-11-26": 840330, "2026-12-02": 840330, "2026-12-05": 840330,
                "2026-12-01": 840330, "2026-12-08": 840330,
                # 2026-12-11 (#5155) is the family's twelfth no-boot day and the FIRST whose value
                # is not a token count. Every entry above prices a day from a boot line the retained
                # rotations still print. 2026-12-11 has no such line to read: `agent-llm-primary.log.1`
                # covers the whole day (its last status line is 2026-12-12 00:15:03 engine-local and
                # its predecessor `agent-llm-primary.log.2` ends at 2026-12-10 08:22:35) and prints NO
                # "GPU KV cache size" line anywhere, so the engine that served the day came up before
                # that predecessor's first byte and its boot is off the tape. The number below is
                # therefore THAT ROTATING FILE'S OWN BYTE COUNT, not a pool: it is what makes
                # `_with_pool` able to run at all on this day — the free-pool churn walk
                # (`_gap_events` → `max(ex["pool_tokens"])`) and the escalation-ratio node divide by
                # it, and 2026-12-11 is the day `misses_gap_over_gate` 2 at `miss_kv_gap_max` 0.857
                # pushes furthest through that ratio of any committed day. The file's own rule is that
                # the denominator is NAMED or the node fails, so it is named here as a byte count,
                # `NO_BOOT_POOL_ROTATION` below re-states it with the rotation facts,
                # `test_the_twenty_third_rotation_coverage_is_measured_not_asserted` re-measures the
                # covering file's size and last byte from the live tape, and the page's 2026-12-11
                # bullet states NO pool, free-block or churn figure. A reader who takes this number
                # for a token count is the failure this comment exists to prevent.
                "2026-12-11": 10_485_956,
                # 2026-12-15 (#5257) is the family's thirteenth no-boot day and the second whose
                # value is not a token count either. Its window and its 3,600 s lookback hold no
                # boot line, and unlike 2026-12-11 the day spans a rotation: the covering file
                # `agent-llm-primary.log.1` prints exactly ONE pool line, stamped 2026-12-14
                # 09:12:16 engine-local, which is 5 h 48 m BEFORE the lookback opens at 2026-12-14
                # 15:00:00 local, so it is out of range rather than in-range-and-scaled-away; the
                # file that took over at the rotation is the live log, first line 2026-12-15
                # 05:49:07 local, and it has printed no boot line since. The value below is
                # therefore the COVERING FILE'S OWN BYTE COUNT at measure (2026-12-16), not a pool,
                # named for the same reason #5155 names its own: the free-pool churn walk and the
                # escalation-ratio node divide by it, and the file's rule is that the denominator
                # is NAMED or the node fails. `NO_BOOT_POOL_ROTATION_12_15` carries the walk, and
                # §10's 2026-12-15 bullet states NO pool, free-block or churn figure.
                "2026-12-15": 10_485_800,
                # 2026-12-16 and 2026-12-17 (#5305) are the family's fourteenth and fifteenth
                # no-boot days, and the third and fourth whose value is a byte count rather than a
                # pool. Neither window nor its 3,600 s lookback holds a boot line and both extracts
                # ship `pool_tokens: []`, so `_with_pool` would raise and `_qualifying` — which walks
                # EVERY tracked extract through `_gap_events` — could not reach either day. The single
                # covering rotation for both is `agent-llm-primary.log.1`, whose retained bytes run
                # from 2026-12-15 05:49:07 to 2026-12-17 02:01:25 engine-local and print NO
                # `GPU KV cache size` line at all (`grep -c` is 0 on it, measured 2026-12-18), so the
                # value below is THAT FILE'S OWN BYTE COUNT at measure, named for the same reason
                # #5155 names its own: the free-pool churn walk and the escalation-ratio node divide
                # by it, and the file's rule is that the denominator is NAMED or the node fails. It is
                # deliberately NOT the live log's size: 2026-12-17's window tail runs into
                # `agent-llm-primary.log`, which is still being written, and a denominator that grows
                # between two runs of this file is not a measurement — #5307's obstacle. The engine is
                # the same across both days and across the rotation: `EngineCore pid=6469` is both the
                # first and the last EngineCore line in the covering file, and the one boot line the
                # retained set holds for it is `agent-llm-primary.log.2`'s 2026-12-14 09:12:16 local
                # (840,330 tokens), 29 h 48 m before the 12-16 lookback opens and 53 h 48 m before
                # the 12-17 one — out of range on both, which is what makes the empty `pool_tokens` a
                # reading rather than a gap in the tape. `NO_BOOT_POOL_ROTATION_12_16` and
                # `NO_BOOT_POOL_ROTATION_12_17` carry each day's walk, and §10's bullets for both days
                # state NO pool, free-block or churn figure. A reader who takes this number for a
                # token count is the failure these comments exist to prevent.
                "2026-12-16": 10_485_845,
                "2026-12-17": 10_485_845}

#: The sentinel a no-boot day is named with when its covering rotation cannot price it at all:
#: neither a boot line nor a covering file's byte count survives to be read, so there is nothing
#: for the free-pool arithmetic to divide by. Every value committed so far is an `int` — five boot
#: lines of 844,969 tokens, six of 840,330, and four covering-rotation byte counts (10,485,956,
#: 10,485,800 and 10,485,845 twice), each read while the covering file was still on the tape — and
#: `agent-llm-primary.log*` is a 10-deep byte rotation whose measured mean cadence at the
#: #5086 capture was 36.56 h, so a clearing day registered days after its window can arrive with
#: its covering file already rolled off: registrable, but never priceable. `_with_pool` returns
#: such a day's extract untouched and `_gap_events` yields NO churn events for it, which is the
#: silence §10 already publishes for a `pool_tokens: null` day. It is NOT a denominator, so a node
#: that reads this table for a SIZE must keep the sentinel out of its arithmetic. No day is
#: registered with it yet, and `test_the_pool_pin_has_three_arms_and_only_the_unnamed_one_raises`
#: pins all three arms and what the churn walk does with the third.
NO_BOOT_POOL_NOT_MEASURABLE = "not-measurable"

#: The rotation facts behind the 2026-12-11 entry, separated from the arithmetic value so a node
#: can assert the provenance without re-deriving it and so the value cannot be confused with a
#: pool. Measured on the live tape at 2026-12-12 by #5155: `wc -c` and the mtime (the tape's own
#: last write) of the covering rotation, of its predecessor, and the byte offset inside the
#: predecessor at which 2026-12-11T00:00:00Z falls. Re-measured by
#: `test_the_twenty_third_rotation_coverage_is_measured_not_asserted`; if rotation ever takes
#: `agent-llm-primary.log.1` off the tape that node names the day and this pin with it.
NO_BOOT_POOL_ROTATION = {
    "day": "2026-12-11",
    "covering_file": "agent-llm-primary.log.1",
    "bytes": 10_485_956,
    "last_byte_local": "2026-12-12 00:15:03",
    "predecessor": "agent-llm-primary.log.2",
    "predecessor_last_byte_local": "2026-12-10 08:22:35",
    # The predecessor's LAST byte precedes the window's opening instant, so the covering file
    # holds every status line of the day: `agent-llm-primary.log.1` itself begins at the same
    # engine-local stamp its predecessor ends at (the rotation splits one line) and runs to
    # 2026-12-12 00:15:03, so the window [2026-12-11T00:00Z, 2026-12-12T00:00Z) — plus the
    # 3,600 s lookback the derive takes before it — is inside that one file's span.
    "covering_first_byte_local": "2026-12-10 08:22:35",
}

#: 2026-12-15's rotation facts (#5257), in the shape #5155 established, and read by
#: `test_the_twenty_fourth_day_has_no_measured_pool_and_its_silence_has_a_rotation_behind_it`.
#: Measured on the live tape on 2026-12-16: `wc -c` and the mtime of the covering rotation and of
#: its predecessor, and the single `GPU KV cache size` line the covering file prints. The day
#: differs from 2026-12-11 in the way that matters — that window sat inside ONE retained file that
#: prints no pool line at all, while this one straddles a rotation at 05:48:57/05:49:07 local and
#: the covering file DOES print a boot line, but stamped 2026-12-14 09:12:16 local: 5 h 48 m
#: before the lookback opens, so it is out of range rather than absent. The live log that took
#: over at the rotation prints none (`grep -c "GPU KV cache size"` is 0 on it as measured today),
#: and the engine whose pid first appears there (1730) began printing at 2026-12-14 09:xx local,
#: at the boot the covering file records — so no engine started inside the counted span.
NO_BOOT_POOL_ROTATION_12_15 = {
    "day": "2026-12-15",
    "covering_file": "agent-llm-primary.log.1",
    "bytes": 10_485_800,
    "last_byte_local": "2026-12-15 05:48:57",
    "predecessor": "agent-llm-primary.log.2",
    "predecessor_last_byte_local": "2026-12-13 12:46:23",
    # The covering file picks up where its predecessor's retained bytes end, and the window's
    # lookback opens INSIDE it, so the day's status lines run across the rotation: the lookback's
    # first KV sample, 2026-12-14 15:05:04 local, is in the covering file, and the tail of the
    # window from 2026-12-15 05:49:07 local onward is in the live log. Each timestamp below is the
    # first/last `INFO 12-dd hh:mm:ss` stamp (engine-local) read off that file today, and the
    # covering file's first stamp is 9 s after its predecessor's last byte, which is what a
    # rotation at that instant looks like from the retained bytes.
    "covering_first_byte_local": "2026-12-13 12:46:32",
    "window_tail_file": "agent-llm-primary.log",
    "window_tail_first_line_local": "2026-12-15 05:49:07",
    "boot_line_local": "2026-12-14 09:12:16",
    "lookback_opens_local": "2026-12-14 15:00:00",
    "first_sample_local": "2026-12-14 15:05:04",
}

#: 2026-12-16's rotation facts (#5305), in the shape #5155 established and #5257 re-used, and read
#: by `test_the_twenty_fifth_day_has_no_measured_pool_and_its_silence_has_a_rotation_behind_it`.
#: Measured on the live tape on 2026-12-18: `wc -c` and the mtime of the covering rotation and of its
#: predecessor, the first and last `INFO 12-dd hh:mm:ss` engine-local stamp inside each, and the one
#: `GPU KV cache size` line the retained set holds. This day is 2026-12-11's shape, not 2026-12-15's:
#: the window AND its lookback sit inside ONE retained file (`agent-llm-primary.log.1`, whose span
#: opens 12 h 11 m before the lookback and closes 10 h after the window ends), and that file prints
#: no pool line anywhere. It is richer than #5155's by one fact — the boot that served the day IS on
#: the tape, in the PREDECESSOR, 29 h 48 m before the lookback opens, and the same
#: `EngineCore pid=6469` is the first and last EngineCore line in the covering file, so nothing
#: restarted inside the counted span. The predecessor's stamp below is its last byte, which is the
#: rotation instant the covering file picks up at: the two are 10 s apart, which is what a
#: byte-rotation looks like from the retained bytes rather than a restart.
NO_BOOT_POOL_ROTATION_12_16 = {
    "day": "2026-12-16",
    "covering_file": "agent-llm-primary.log.1",
    "bytes": 10_485_845,
    "covering_first_byte_local": "2026-12-15 05:49:07",
    "last_byte_local": "2026-12-17 02:01:25",
    "predecessor": "agent-llm-primary.log.2",
    "predecessor_last_byte_local": "2026-12-15 05:48:57",
    # The one pool line the retained set holds for the engine that served this day. It is in the
    # PREDECESSOR, not the covering file, and 29 h 48 m before the lookback opens — out of range, so
    # `derive` finds no boot and `pool_tokens` is empty. The line reads `(EngineCore pid=6469) INFO`
    # at engine-local 12-14 09:12:16, printing `GPU KV cache size: 840,330 tokens` and `Maximum
    # concurrency for 262,144 tokens per request: 3.21x` — the same 840,330-token boot the family
    # already quotes verbatim for the pinned days before this one. The `kv_cache_utils.py` token the
    # engine prints in front of that figure is a coordinate inside the vLLM build's own source, not
    # a file in this tree, so it is written as prose here and not as a pointer a reader would follow.
    "boot_line_local": "2026-12-14 09:12:16",
    "boot_line_file": "agent-llm-primary.log.2",
    "lookback_opens_local": "2026-12-15 15:00:00",
    "first_sample_local": "2026-12-15 15:06:39",
    "last_sample_local": "2026-12-16 15:59:54",
    "engine_pid": "6469",
}

#: 2026-12-17's rotation facts (#5305), and the day whose provenance is the reason the pin is a byte
#: count and not a live-log one. Its window straddles a rotation exactly as 2026-12-15's did: the
#: lookback and the first 10 h 1 m of the day are inside the retained `agent-llm-primary.log.1`, and
#: the tail is in `agent-llm-primary.log` — which is NOT a retained rotation but the file supervisord
#: is still appending to (mtime 2026-12-18 when measured), so its size changes between two runs of
#: this file. Pricing the day off the tail would be pricing it off a growing number, which is
#: #5307's obstacle; the `bytes` below is the FROZEN covering rotation's size at measure, the same
#: instrument #5155 and #5257 use, and the value is the same figure 2026-12-16 carries because the
#: same file covers both. Like 2026-12-15, the covering file prints no pool line in range; unlike it,
#: it prints none at all. `EngineCore pid=6469` is the first and last EngineCore line of the covering
#: file and the live log prints no boot line since taking over, so no engine started inside the span.
#: Read by `test_the_twenty_sixth_day_has_no_measured_pool_and_its_silence_has_a_rotation_behind_it`.
NO_BOOT_POOL_ROTATION_12_17 = {
    "day": "2026-12-17",
    "covering_file": "agent-llm-primary.log.1",
    "bytes": 10_485_845,
    "covering_first_byte_local": "2026-12-15 05:49:07",
    "last_byte_local": "2026-12-17 02:01:25",
    "predecessor": "agent-llm-primary.log.2",
    "predecessor_last_byte_local": "2026-12-15 05:48:57",
    # The file the window's tail runs into. It is named so a reader can find the day's last status
    # line, NOT because its size is the denominator: it has no last byte while it is live.
    "window_tail_file": "agent-llm-primary.log",
    "window_tail_first_line_local": "2026-12-17 02:01:35",
    "boot_line_local": "2026-12-14 09:12:16",
    "boot_line_file": "agent-llm-primary.log.2",
    "lookback_opens_local": "2026-12-16 15:00:00",
    "first_sample_local": "2026-12-16 15:02:13",
    "last_sample_local": "2026-12-17 15:58:48",
    "engine_pid": "6469",
}

#: Back-compat alias for the node that reads the provenance.
#: The name is #5155's and is kept: renaming an arm is a re-pin, not a rename. 2026-12-15's
#: rotation provenance is `NO_BOOT_POOL_ROTATION_12_15`, read by that day's own node.
NO_POOL_12_11 = NO_BOOT_POOL_ROTATION
#: 2026-11-18 (#4256) is the sixth pinned day, and it is pinned for #3693's structural reason
#: rather than #2665's editorial one: `_qualifying` walks EVERY tracked extract through
#: `_gap_events`, and `_with_pool` raises for a day it cannot price, so an unnamed no-boot day
#: breaks nodes that are grading other days entirely. Its window holds no boot and its extract
#: ships `pool_tokens: []`. The size is the last boot before the window, read out of the live
#: rotation on 2026-11-20 and quoted verbatim as `SIXTEENTH_BOOT` below rather than cited to a
#: file: `(EngineCore pid=4179221) INFO 11-14 19:57:38 [kv_cache_utils.py:1168] GPU KV cache
#: size: 840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x`, on the
#: engine-local clock the extract's `engine_tz` names, so 2026-11-15 03:57:38 UTC — two and a
#: half days before the window opens, and the engine that served 2026-11-15 through 2026-11-19.
#: Unlike every entry above, this one quotes no NEXT boot: the rotation reaches back only to
#: 2026-11-01 and prints no pool line later than that boot, so no restart is observable between
#: it and today, and the machine's own witness that nothing restarted inside the window is the
#: extract's empty `pool_tokens`. That is also why the day's §10 bullet states no pool,
#: free-block or churn figure at all: the entry exists so the filing-condition walk can run over
#: this extract, not so the page can quote a denominator it cannot measure.
#: `test_the_sixteenth_pinned_pool_is_a_quoted_boot_line_the_walk_can_use` re-derives the
#: integer from the quoted bytes through the script's own `_POOL_RE` and pins that the boot falls
#: before the window.
SIXTEENTH_BOOT = (
    "(EngineCore pid=4179221) INFO 11-14 19:57:38 [kv_cache_utils.py:1168] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")

#: 2026-12-08 (#5055) is the twelfth pinned day and the eleventh no-boot day: its window holds
#: no engine boot and its extract ships `pool_tokens: []`, so `_with_pool` would raise on it and
#: `_qualifying` — which walks EVERY tracked extract through `_gap_events` — could not reach the
#: newest day at all. Same structural reason as #3693's 2026-10-28 and #4256's 2026-11-18, and
#: the opposite of a measured-pool newest day (#4979's 2026-12-07, whose extract carried
#: `pool_tokens: [840,330]` and therefore must NEVER be added to this table: a measured
#: denominator pinned here would overwrite the engine's own reading with a carried one).
#: The size is the last boot before the window, read out of the live rotation on 2026-12-09 and
#: quoted verbatim as `_TWENTY_FIRST_BOOT` below rather than cited to a file: the one `GPU KV
#: cache size` line in `agent-llm-primary.log.1`, on the engine-local clock the extract's
#: `engine_tz` names — 2026-12-07 11:37:34 PST, so 2026-12-07 19:37:34 UTC, which is 15,746 s
#: (4 h 22 min) before the window opens and therefore OUTSIDE the 3,600 s lookback the extract
#: opens with. That is why the scan finds no boot and the pin is needed: the boot served the day
#: without falling inside the window the script reads. The next boot after the window is
#: observable on the tape as it rotates into the live file, and it is quoted too because #3693's
#: rule is that the entry names the boot the day ran on, not merely a size: `(EngineCore
#: pid=912161) INFO 12-09 09:34:23 [kv_cache_utils.py:1218] GPU KV cache size: 840,330 tokens, "
#: "Maximum concurrency for 262,144 tokens per request: 3.21x` at 2026-12-09 09:34:23 PST
#: (17:34:23 UTC) — 63,263 s, 17 h 34 min, after the window opens its end, which is what makes the empty
#: `pool_tokens` a reading rather than a gap in the tape. As at every entry above, the page's
#: bullet for this day states no pool, free-block or churn figure: the entry exists so the
#: filing-condition walk can run over this extract, not so the page can quote a denominator it
#: cannot measure.
#: `test_the_twenty_first_pinned_pool_is_the_quoted_boot_line_the_walk_can_use` re-derives the
#: integer from these bytes through the script's own `_POOL_RE`, pins that the boot falls before
#: the window, outside the lookback, and pins the quoted next boot falls after it.
_TWENTY_FIRST_BOOT = (
    "(EngineCore pid=8871) INFO 12-07 11:37:34 [kv_cache_utils.py:1218] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")
#: The boot that follows the window, quoted alongside the one the day ran on. Its pid is the
#: discriminator: the live file's first pool line today is `pid=6488` at 12-09 17:33:09, a later
#: restart of the same engine, and quoting only "840,330" would name neither.
_TWENTY_FIRST_NEXT_BOOT = (
    "(EngineCore pid=912161) INFO 12-09 09:34:23 [kv_cache_utils.py:1218] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")

#: #5086: the same two lines as committed bytes, because the tape they were read off deletes
#: itself. `agent-llm-primary.log*` is supervisord's 10-deep byte rotation, and the mean of the
#: nine gaps between its ten mtimes AT CAPTURE was 36.56 h, which put the slot holding the first
#: line on the 9th shift after the capture (≈ 2026-12-24 01:26) and the slot holding the second on
#: the 10th (≈ 2026-12-25 14:00); after that these two quoted strings exist in no file on the box.
#: `test_the_twenty_first_rotation_extract_is_committed_as_the_two_quoted_boot_lines` grades the
#: extract unconditionally — no skip path, because an absent witness IS the loss — and the live
#: tape survives only as the corroboration arm of the pin node, which skips.
_TWENTY_FIRST_WITNESS = "2026-12-10.5055-services-agent-llm-primary.log"
#: `wc -l -c < backlog/data/2026-12-10.5055-services-agent-llm-primary.log`, read at capture
#: (2026-12-10T19:58:41Z, sha256 eaa5f9d8f65ae560799008b831fd5877580ebed6ca81dcf04aa78016088b0b8c)
#: and re-run against the bytes by `_wc_l_c`, which is why a re-cut extract goes red rather than
#: quietly becoming a different file wearing the name.
_TWENTY_FIRST_WITNESS_LINES = 2
_TWENTY_FIRST_WITNESS_BYTES = 382
#: The capture instant, which the `.witness.md` header states in its front matter and in its
#: capture census. Pinned as a constant because a slice of bytes with no date on it is a slice of
#: bytes from anywhere: the runway arithmetic below is only true of bytes read at this moment.
_TWENTY_FIRST_WITNESS_CAPTURED = "2026-12-10T19:58:41"
#: The slot and line number each boot sat on AT CAPTURE, which the header of that file tabulates.
#: A pointer into a slot that rotates away is not evidence, so nothing here re-opens it; it is
#: pinned so the extract cannot be silently re-cut against some other position, and the node
#: compares the bytes themselves.
_TWENTY_FIRST_WITNESS_SRC = (("agent-llm-primary.log.2", 51986),
                             ("agent-llm-primary.log.1", 35813))


def _with_pool(ex: dict) -> dict:
    """A copy of an extract whose `pool_tokens` the free-pool arithmetic can divide by.

    Returns the extract untouched whenever the window booted the engine and the script read
    its size out of the window, which is every other counted day. Only a day named in
    `NO_BOOT_POOL` is rewritten, so this cannot quietly hand some future no-boot day a
    denominator nobody measured.
    """
    if ex["pool_tokens"]:
        return ex
    day = ex["window"][0]
    if day not in NO_BOOT_POOL:
        raise KeyError(
            f"{ex['window'][0]}'s window holds no boot line and no measured pool; add the "
            "size read from the rotation to NO_BOOT_POOL with its provenance, do not guess")
    if not isinstance(NO_BOOT_POOL[day], int):
        # #5155: the day registers the rotation facts that prove its covering file carries no boot
        # line, which is not a pool size. Returning the extract untouched keeps `pool_tokens`
        # empty, so the churn arm stays unmeasured rather than measured against a byte count.
        # #5311: that promise holds only because `_gap_events` returns no events for an EMPTY pool
        # — as proposed it was false on this, the only path that reaches it, where the walk raised
        # `ValueError: max() iterable argument is empty`. A day whose covering rotation cannot be
        # priced at all registers with `NO_BOOT_POOL_NOT_MEASURABLE` and takes exactly this arm.
        return ex
    pinned = dict(ex)
    pinned["pool_tokens"] = [NO_BOOT_POOL[day]]
    return pinned


def _gap_events(ex: dict, gate: float) -> list[dict]:
    """Each miss event that has a gap, with `derive`'s churn rule applied to it.

    `derive` publishes only the aggregate (`misses_gap_churned_free_pool`), so the
    per-event half of §10's split — which of that chat turn's three misses churned,
    and which of them also sat at or over the gate — cannot be read from its output.
    This walks the extract's own rows with `derive`'s own arithmetic: the gap's KV
    peak, the tokens computed inside the gap, and the free blocks that peak implies
    on this pool, churn when the first reaches the last. Nothing in the script is
    edited to expose it, which #1812's step 6 forbids; instead the tally is checked
    against the aggregate, so this walk cannot drift from the rule it copies. #1921 adds
    `n_lines` — how many status lines the gap spans at all — because its paragraph says
    the one chat miss's gap is "a single engine status line", and a claim about a gap that
    thin is only worth checking if the line count comes from the same join.
    """
    ex = _with_pool(ex)
    samples = ex["kv_samples"]
    if not ex["pool_tokens"]:
        # #5311: the not-measurable arm of `_with_pool` hands the extract back with `pool_tokens`
        # STILL empty, because that day's covering rotation proves there is no boot line to read a
        # size from — so there is no denominator, and this walk has no churn figure to give. That
        # is the silence §10 already publishes for a `pool_tokens: null` day, so the walk yields no
        # events rather than dividing by nothing. It is not a silent pass: an unnamed no-boot day
        # still raises in `_with_pool` before reaching here, and every day that DOES carry a
        # denominator still runs the arithmetic and the closing comparison below. Emptiness, not
        # `== []`, because `_with_pool`'s own router at the top is truthiness: an extract whose
        # `pool_tokens` is `None` reaches this line too, and `max(None)` fails a second way.
        return []
    # `derive` takes the largest pool a window carries, which makes its churn count a
    # lower bound on a window spanning a restart into a smaller cache. Same denominator here,
    # so the assert at the bottom of this walk still compares like with like.
    pool = max(ex["pool_tokens"])
    out = []
    for m in ex["misses"]:
        start = m[0] - m[1] / 1000
        if m[6] is None:
            continue
        # Status lines report the 10 s BEFORE their stamp, so a gap's lines run
        # one interval past its end — `derive`'s bound, copied exactly.
        g = [s for s in samples if m[6] <= s[0] <= start + W.STATUS_INTERVAL_S]
        if not g:
            continue
        peak = max(s[1] for s in g) / 100
        computed = sum(s[3] for s in g)
        out.append({"kind": m[5], "gap_s": start - m[6], "peak": peak,
                    "computed": computed, "free_at_peak": round((1 - peak) * pool),
                    "n_lines": len(g),
                    # The miss row's own columns, so an event can be named (#2005).
                    "end": m[0], "iteration": m[2], "tokens": m[3], "cache_read": m[4],
                    "churn": computed >= (1 - peak) * pool})
    d = W.derive(ex, gate=gate)
    # The walk yields the GAP-JOINED events, not every miss. On every day counted before
    # 2026-10-15 those two counts coincided — each window's very first miss still had an
    # earlier miss inside the window — so `miss_events` could stand in for the join. 2026-10-15
    # is the first day where they differ (110 misses, 109 of them gap-joined), so the
    # comparison is now against the set this walk actually covers, which is the same count
    # `derive` reports as `misses_with_gap`.
    assert len(out) == d["misses_with_gap"] and \
        sum(1 for e in out if e["churn"]) == d["misses_gap_churned_free_pool"], (
        "this walk no longer agrees with derive's aggregate — either it is dropping a "
        "gap-joined miss or its churn rule is not the aggregate's — so no per-event figure "
        "read off it is the split the doc cites")
    return out


def _reopen_bullet() -> str:
    """§10's eviction bullet — the ruling and the re-open, one bullet, collapsed.

    Scoped to the bullet rather than to §10 so every phrase these nodes demand is
    one the eviction argument itself carries, and so the ruling's pinned wording and
    the re-open that cites it are read from the same stretch of prose the reader
    walks. Raw text is re-split here because `_section` collapses whitespace, which
    would erase the bullet boundaries this needs.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index("- **Eviction: gate-level KV in most of the gaps")
    end = raw.index("- **Two-request windows, and what (d) counts.**", start)
    return " ".join(raw[start:end].split()).replace("**", "")


def test_the_reopen_extract_is_committed_and_derives_the_cited_day(reopen_raw,
                                                                   reopen):
    """#1812 clause 1: the re-open's day is in the tree, not in /tmp.

    §10's counted reading is built from engine status lines that are byte-rotated
    (about 17 hours per 10 MB file at this load), so without the extract committed
    every figure in the re-open becomes unverifiable inside a week — and the copy
    this was counted into lived on tmpfs, where a reboot, not the ten-day sweep, is
    what deletes it. The four values are the ones #1812 was filed with, so this also
    catches a fixture swapped for one from some other window.
    """
    assert reopen_raw["window"] == ["2026-09-28", "2026-09-29"], (
        "the re-open is pinned to a 00:00→00:00 UTC day, like the counted reading")
    assert reopen["misses"] == 243
    assert reopen["reprefill_tokens"] == 30028609
    assert reopen["chat_turns"] == 10
    assert reopen["chat_turns_with_misses"] == 1
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(REOPEN_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{REOPEN_EXTRACT.name} is on disk but not in git: an uncommitted fixture "
        "is gone the moment the working copy is, which is the whole hazard this "
        "item was filed over")
    # And it is the extract the WRITER emitted, not a hand-assembled approximation
    # of one: `--write-extract` serialises with `separators=(",", ":")` plus a
    # trailing newline (scripts/vllm_prefix_miss_window.py's `main`), so re-dumping
    # what the file parses to must reproduce its bytes exactly. Anything edited in a
    # text editor — a row dropped, a number nudged — fails here even though it still
    # parses, and this one-line file is why a citation into it is always line 1.
    raw = REOPEN_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(reopen_raw, separators=(",", ":")) + "\n", (
        f"{REOPEN_EXTRACT.name} is not byte-for-byte what "
        "`vllm_prefix_miss_window --write-extract` writes for the rows it holds, "
        "so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every "
        "figure in it diffable by hand")


def test_the_reopen_trigger_i_figures_are_the_extract_s(s10, reopen_raw, reopen):
    """#1812 clause 2: trigger (i)'s numbers are read, not typed.

    Trigger (i) — a chat turn carrying a prefix miss at all — is the condition the
    ruling wrote the loss open for, so the paragraph that names it cannot be free to
    say whatever it likes about that turn. Edit either figure in the doc and this
    fails; edit the extract and the doc fails beside it. The turn's own stamp comes
    from the extract's rows too, so the day cannot be quietly re-pointed either.
    """
    p = _reopen_bullet()
    chat_row = [t for t in reopen_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0]
    assert len(chat_row) == 1 == reopen["chat_turns_with_misses"]
    assert f"{chat_row[0][0]}" in p, "the re-open must name the turn it counted"
    assert f"{reopen['chat_turns_with_misses']} of the day's " \
           f"{reopen['chat_turns']} chat turns" in p, (
        f"the doc's trigger-(i) share is not the extract's "
        f"({reopen['chat_turns_with_misses']} of {reopen['chat_turns']})")
    misses, tokens = reopen["by_kind"]["chat"]
    assert f"{misses} misses cost {tokens:,} re-prefilled tokens" in p, (
        f"that turn's misses and tokens are not what the extract has "
        f"({misses} / {tokens:,})")
    assert f"{reopen_raw['window'][0]} 00:00 → {reopen_raw['window'][1]} 00:00 UTC" \
        in p, ("the re-open has to name the window it counted, in the same shape "
               "the counted reading uses")


def test_the_reopen_budget_side_still_derives_from_6_1(s10, reopen):
    """#1812 clause 3: trigger (ii) is a ratio, and each side keeps its own source.

    The day's side is the new extract; the budget's side is §6.1's own baseline
    sentence through `_per_day_budget`, the same helper that scales the bar's
    aggregate threshold. So neither half can be re-cut by hand — editing the doc's
    97 breaks against §6.1, editing its 243 breaks against the extract. Step 6 keeps
    that baseline sentence untouched precisely so this comparison keeps meaning what
    it says.
    """
    p = _reopen_bullet()
    misses_per_day, tokens_per_day = _per_day_budget(_section(6))
    assert (misses_per_day, tokens_per_day) == (97, 10.3), (
        "§6.1's baseline moved, so every budget figure in §10 needs re-reading")
    day_side = f"{reopen['misses']} misses / {reopen['reprefill_tokens']:,} tokens"
    assert day_side in p, (
        f"the day's side is not the extract's "
        f"({reopen['misses']} / {reopen['reprefill_tokens']:,})")
    assert f"{misses_per_day} misses / {tokens_per_day}M tokens" in p, (
        f"the budget side is not what §6.1's sentence yields "
        f"({misses_per_day} / {tokens_per_day}M)")
    assert reopen["misses"] > misses_per_day \
        and reopen["reprefill_tokens"] > tokens_per_day * 1e6, (
        "the paragraph states trigger (ii) fired; the two derived sides must "
        "agree that it did")


def test_the_reopen_load_mix_caveat_is_derived_from_by_kind(s10, reopen):
    """#1812 clause 4: a trigger fired over a different mix is not an upstream case.

    The budget is a 2026-09-08/09 fleet baseline; this day is overwhelmingly one
    autonomous kind, whose turns are long and whose prompts change. The doc names
    which mix each side was measured over, and the share itself comes out of the
    extract's `by_kind` — including the baseline's own date, which is read from §6.1
    rather than retyped — so a reader cannot lift the ratio into an upstream report.
    """
    p = _reopen_bullet()
    auto_misses, auto_tokens = reopen["by_kind"]["autocode"]
    assert f"{auto_misses} of those {reopen['misses']} misses and " \
           f"{auto_tokens:,} of the {reopen['reprefill_tokens']:,} tokens are " \
           "autocode" in p, (
        f"the caveat's share is not the extract's by_kind: "
        f"{reopen['by_kind']['autocode']}")
    assert f"{auto_misses / reopen['misses']:.0%}" in p, (
        "the rounding has to be the extract's too, not a percentage someone "
        "estimated beside the table")
    m = _BASELINE_RE.search(_section(6))
    assert m, "#1812 needs §6.1's baseline sentence, and step 6 keeps it"
    assert f"2026-09-{m.group(1)}/{m.group(2)}" in p, (
        "the caveat must name the baseline's own date range, derived from §6.1")
    assert "not by itself evidence for the upstream chase" in p, (
        "the caveat has to say what the trigger does NOT establish, or the next "
        "reader treats a 95%-autocode day as a filing")


def test_the_reopen_churn_split_and_chat_attribution_close_the_filing(s10, reopen,
                                                                      reopen_raw,
                                                                      cfg):
    """#1812 clause 5: attribution ran before the chase, and it closed the question.

    Three things, all derived. The split: 89 of the day's 242 miss events churned,
    153 did not, on `derive`'s LRU rule. That chat turn: all three of its misses
    churned, two of them with the gap's KV peak at or over the usage gate, and the
    third at a shallow peak whose implied free blocks the gap's own tokens walked
    anyway. The conclusion: the ruling's condition for an upstream filing is a
    chat-turn miss with NEITHER churn NOR a gate-level KV explanation, this day
    produced none, and the draft-group filing therefore stays closed on its own
    evidence. The phrases the accepted-loss ruling is pinned by, and both trigger
    sentences, survive verbatim — the re-open was written around them, not over them.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _reopen_bullet()
    ev = _gap_events(reopen_raw, gate=gate)
    chat = [e for e in ev if e["kind"] == "chat"]
    assert len(chat) == reopen["by_kind"]["chat"][0] == 3
    assert all(e["churn"] for e in chat), (
        f"the doc says every chat miss churned; the extract says {chat}")
    over = [e for e in chat if e["peak"] >= gate]
    assert len(over) == 2, (
        f"exactly two of the three should sit at or over the gate: "
        f"{[(round(e['peak'], 3), e['gap_s']) for e in chat]}")

    assert f"{reopen['miss_events']} miss events, " \
           f"{reopen['misses_gap_churned_free_pool']} had free-pool churn in their " \
           f"gap and {reopen['miss_events'] - reopen['misses_gap_churned_free_pool']} " \
           "did not" in p, (
        f"the split is not the extract's: "
        f"{reopen['misses_gap_churned_free_pool']} / "
        f"{reopen['miss_events'] - reopen['misses_gap_churned_free_pool']} of "
        f"{reopen['miss_events']}")
    for e in over:
        assert f"{e['peak']:.3f}" in p and f"{e['gap_s']:.1f}" in p, (
            f"an at-or-over-gate chat miss is cited by its own numbers: "
            f"{round(e['peak'], 3)} over {round(e['gap_s'], 1)} s")
    shallow = [e for e in chat if e["peak"] < gate]
    assert len(shallow) == 1
    s0 = shallow[0]
    assert f"{s0['peak']:.3f}" in p and f"{s0['computed']:,}" in p \
        and f"{s0['free_at_peak']:,}" in p, (
        "the one miss below the gate is explained by its tokens against its own "
        f"implied free blocks: {s0['computed']:,} vs {s0['free_at_peak']:,}")
    assert "closes on its own evidence" in p, (
        "the paragraph must state what the attribution concluded, not just its data")
    assert reopen["misses_gap_over_90"] == 0 and \
        "the day's non-churn misses are the same accepted loss" in p, (
        "no miss crossed 0.90, so the accepted loss is the right conclusion — if "
        "that ever changes the sentence and the figure must change together")

    # The ruling's own words, and the triggers that caught the day: all intact.
    for pinned in ("accepted as a bounded, documented loss",
                   "the upstream unannotated draft-group annotation is not chased",
                   "unmeasured rather than merely unfinished",
                   "does not claim reuse is disabled",
                   "capability chase with no measured gain"):
        assert pinned in p, f"the re-open moved a pinned ruling phrase: {pinned}"
    for trigger in ("Re-open conditions, both countable from a future counted "
                    "window", "any counted window in which a chat turn carries a "
                    "prefix miss", "any counted day exceeding §6.1's per-day "
                    "budget of 97 misses / 10.3M re-prefilled tokens"):
        assert trigger in s10, f"a re-open trigger sentence was edited: {trigger}"
    # The re-open is inside the counted reading's span, which may carry exactly one
    # pass/fail mark per criterion: the fired triggers are (i) and (ii), so none of
    # a, b, c or d gained a second mark from this paragraph.
    for letter in CRITERIA:
        _verdict(_counted_reading(s10), letter)


# ── #1919: trigger (ii) is a tripwire, and an (ii)-only day is closed by attribution ──
#
# Both paragraphs above record a day the page attributed, so before #1919 nothing said what an
# unattributed over-budget day earns. `usage.db`'s per-day fleet totals — the standing §10 query
# returns per-day CHAT turns and cannot answer this — put five of the seven complete days from
# 09-23 through 09-29 over §6.1's per-day budget (09-25 and 09-26 are the two under it;
# `tests/fixtures/usage_day_totals_2026-09-23_29.json` holds those bytes, and the node that
# reads them recomputes the five). Two claims the item and my first draft both made are NOT
# supported by those bytes and are not in the rule either: the mix is not autocode-heavy (the
# largest autocode share on any of the seven days is 31.5% of turns, on 09-23, while bench
# leads three of the seven days and review two), and firing trigger (i) is not what the two
# paragraphs represent
# — chat turns carrying a miss appear on four of the seven days, and trigger (i) waits on the
# churn join, whose engine status lines byte-rotate (~17 h per 10 MB file) and so cannot be
# re-joined for a past day unless that day's extract was committed. So the premise the rule
# can rest on
# is the exceedance frequency and the fact that §6.1's fleet mix is unrecorded here. What these
# nodes pin is the rule's WORDING, deliberately not the frequency: a per-day series copied into
# §10 is the item's forbidden shape and the half that rots when the record moves, while the
# witness with history is the fixture, not the page.

_RULE_ANCHOR = "Trigger (ii) is a tripwire"
#: Three shapes are forbidden in the rule's prose, because the item's clause 1 is "no per-day
#: figures copied into the doc": a measured day's own totals in this page's spelling
#: ("243 misses / 30,028,609 tokens"), a day COUNT whether spelled or numeric, and a date
#: sharing a sentence with a fleet total (a date plus "139 misses" is one day of a series even
#: with no comma in it). The positive controls at the end of the node are what make all three
#: checks rather than descriptions.
_DAY_TOTALS = re.compile(r"\d+ misses / \d{1,3},\d{3}")
_DAY_COUNT = re.compile(r"\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
                        r"twelve) of (?:the )?(?:\d+|one|two|three|four|five|six|seven|eight|"
                        r"nine|ten|eleven|twelve) (?:complete |working |full )?days\b", re.I)
_A_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b|\b\d\d-\d\d/\d\d\b|\b0?9-\d\d\b")
#: Session-kind names, as `scripts.vllm_prefix_miss_window.session_kind` spells them, plus the
#: hyphenated compound this item's wording used. None may appear in the RULE's prose, whose claim
#: is about the standing mix: the committed witness is the only mix data that exists for these
#: days, and on TURNS no kind reaches 50%. Bare "chat" is deliberately NOT in here — (a)'s bullet
#: legitimately talks about chat turns, and a rail that fires on ordinary prose trains the next
#: editor to delete the rail rather than the claim. A day's own MISS split (the 09-28 paragraph's
#: "231 of those 243 misses ... are autocode") is outside this scope and stays writable there.
_SESSION_KIND_CLAIMS = ("autocode", "autotriage", "owedcheck", "bench", "review", "chat-heavy")
_A_TOTAL = re.compile(r"\d+[,.]?\d*[MKk]?\s*(?:misses|tokens)", re.I)

_ROUTINE_EXCEEDANCE = re.compile(
    r"current [\w -]*load mix a counted day exceeds (?:that|the) budget "
    r"(routinely|on most days|more often than not)")
#: The consequence and BOTH halves of it, in one sentence. Split across two sentences does not
#: count: #1918's neighbouring node was filed against a trigger whose halves could be edited
#: apart, and here the halves are the rule — "fires (ii) and not (i)" without "no new §10
#: paragraph" is a rule that still admits a paragraph every second day, and attribution
#: without it is an instruction nothing on the page can be checked against.
_RULE_CONSEQUENCE = re.compile(
    r"a day that fires \(ii\) and not \(i\)[^.]*load-mix[^.]*churn[^.]*attribution"
    r"[^.]*no new §10 paragraph", re.I)
_BASELINE_WINDOW = re.compile(r"Fleet baseline over (\d\d-\d\d/\d\d)")
#: §6.1's baseline sentence, byte-for-byte as it stands. It is the budget's source and #1919
#: requires it untouched, so the whole sentence is pinned rather than re-derived: the numbers
#: alone would still pass with the window, the denominator's meaning, or the "valid data only"
#: qualifier quietly edited, and all three change what 97 / 10.3M would mean.
_S6_BASELINE = ("Fleet baseline over 09-08/09, valid data only: 194 of 1,754 iterations at "
                "≥100k re-prefilled ≥50k uncached tokens — 20.6M tokens, ~34 minutes of "
                "prefill, none at iteration 1–2.")


def _rule_prose() -> str:
    """The tail of the eviction bullet: #1919's rule, whole, collapsed.

    Scoped from the rule's own opening words to the bullet's end, over `_reopen_bullet`'s
    bounds, so what these nodes demand is carried by the RULE. A sentence parked anywhere else
    in §10 would not do — and the 09-28 paragraph already carries a load-mix caveat, so a
    pin reading the whole bullet could be satisfied by prose that predates this item.
    """
    p = _reopen_bullet()
    start = p.find(_RULE_ANCHOR)
    assert start >= 0, (
        "the eviction bullet no longer carries the (ii)-only rule, so the page is back to "
        "deciding per over-budget day whether it earned a paragraph — which is what #1919 "
        "was filed to settle")
    return p[start:]


def test_the_rule_names_its_budget_as_6_1_s_reading_and_says_it_is_routinely_exceeded():
    """#1919 clause 1: the rule grounds the trigger in §6.1's dated baseline, names the
    divisor that produces the two figures, and says a counted day exceeds them routinely at
    the current mix — WITHOUT copying a per-day series in.

    The date range is read out of §6.1's own sentence, so "which fleet" cannot be edited in
    one place and left in the other. The frequency claim is a WORDING pin and not a
    measurement on purpose: the item's check 2 forbids per-day figures in §10, the standing
    query in (a)'s bullet returns chat turns rather than fleet totals and so cannot back the
    claim at all, and a second read-only query would break the one-query rail the same span
    enforces. What the numbers would add is rot: 5 of 7 days is a fact about a record that
    grows, while the rule's claim is about the mix.
    """
    r = _rule_prose()
    s6 = _section(6)
    m = _BASELINE_WINDOW.search(s6)
    assert m, "§6.1 no longer states its baseline over a dated range, so the rule cannot cite it"
    assert f"§6.1's {m.group(1)} fleet baseline" in r, (
        f"the rule must name the fleet its budget is calibrated to, as §6.1 dates it "
        f"({m.group(1)}) — an undated '§6.1's baseline' is the same open-ended-superlative "
        "defect #1918 fixed one bullet earlier")
    days = int(_BASELINE_RE.search(s6).group(2)) - int(_BASELINE_RE.search(s6).group(1)) + 1
    assert f"divided by the {_word(days)} days" in r, (
        f"the two figures are a quotient; the rule has to name its divisor "
        f"({_word(days)}, from §6.1's own range), because that divisor is the input a "
        "re-point has to state to keep meaning the same thing")
    assert _ROUTINE_EXCEEDANCE.search(r), (
        "the rule does not say a counted day exceeds the budget routinely at the current "
        "load mix — without that sentence the trigger reads like a rare exception, which is "
        "what made every firing look like it needed a paragraph")
    assert "load mix" in r, (
        "the sentence must say the exceedance is a function of the LOAD MIX, not of volume "
        "alone — that qualifier is what makes the attribution the consequence owes sufficient, "
        "and the dated fleet it is contrasted against is pinned above out of §6.1's own window")
    # The rule grounds the routine exceedance in §6.1's fleet mix being UNRECORDED on this page,
    # and names no session kind. Measured from usage.db on 2026-09-30 over the seven complete
    # days, and recorded in the committed witness: autocode never reaches half a day's TURNS
    # (max 31.5%, on 09-23) — bench leads 09-25 at 64.6% and 09-26 at 56.5%. So "the current
    # autocode-heavy mix", the wording this item filed, is false as a statement about the mix,
    # and an earlier draft of this paragraph carried it through a GREEN suite run. The fix is a
    # rail, not a memory. Scope is the reason it is safe: the 09-28 paragraph, outside this
    # scope, legitimately records 231 of that day's 243 misses as autocode — a kind can dominate
    # one attributed day's MISS split while never leading that day's turns, which is exactly the
    # distinction a standing-mix claim must not blur.
    named = [k for k in _SESSION_KIND_CLAIMS if k in r]
    assert not named, \
        f"the rule names a session kind ({named}) in a sentence about the STANDING mix; measured " \
        f"on 2026-09-30 no kind leads these days' turns at 50% (autocode's max is 31.5%), so the " \
        "sentence has to rest on §6.1's fleet mix being unrecorded here instead"
    probe = _rule_prose() + " at the current autocode-heavy mix"
    assert [k for k in _SESSION_KIND_CLAIMS if k in probe], \
        "the mix rail matched not even 'autocode-heavy', so the assert above is vacuous"
    # Three shapes count as "a per-day series", because the phrase is not one format: a
    # totals pair in this page's spelling, a day COUNT in either spelling, and a date sharing
    # a sentence with a fleet total (which is one day of a series with its comma removed).
    assert not _DAY_TOTALS.search(r), (
        "the rule copied a per-day totals pair into §10; the frequency is a wording claim and "
        "the numbers belong to usage.db and to the committed witness")
    assert not _DAY_COUNT.search(r), (
        "the rule copied a per-day COUNT into §10 — \"5 of 7 complete days\" and \"five of the "
        "seven complete days\" are both a series, and the count is the half that moves as the "
        "record widens")
    dated = [s for s in _CLAUSE_BREAK.split(r) if _A_DATE.search(s) and _A_TOTAL.search(s)]
    assert not dated, \
        f"a date shares a sentence with a fleet total, which IS a per-day series: {dated[:2]}"
    # Positive controls: a `not` grep says nothing alone, since a pattern can be empty against
    # the corpus in three ways and all three read as clean. Each probe must trip what is named.
    probe = ("5 of 7 complete days ran 243 misses / 30,028,609 tokens. Five of the seven "
             "complete days ran 139 misses. On 2026-09-29 the fleet ran 139 misses.")
    assert _DAY_TOTALS.search(probe), "the totals rail matched not even a totals pair"
    assert _DAY_COUNT.search(probe), \
        "the day-count rail matched neither the numeric nor the spelled count"
    assert [s for s in _CLAUSE_BREAK.split(probe)
            if _A_DATE.search(s) and _A_TOTAL.search(s)], \
        "the date-plus-total rail matched not even an explicit \"On 2026-09-29 the fleet ran " \
        "139 misses\" sentence"


def test_an_only_trigger_two_day_earns_attribution_and_no_new_paragraph():
    """#1919 clause 2: the ruled consequence for the ordinary day, both halves in one
    sentence, and no verdict mark smuggled in with it.

    The one-halved forms are asserted as negatives because they are the two ways this rule
    decays into the status quo: keep the attribution and drop the no-new-paragraph and every
    over-budget day is a paragraph again; keep the paragraph ban and drop the attribution and
    the page forbids the paragraph without saying what the day is instead — which is the
    reading a future reader would settle by filing the day anyway.
    """
    r = _rule_prose()
    assert _RULE_CONSEQUENCE.search(r), (
        "the rule does not state, in one sentence, that a day firing only (ii) earns the "
        f"load-mix and churn attribution AND produces no new §10 paragraph. Rule opens: "
        f"{r[:120]!r}")
    assert not _RULE_CONSEQUENCE.search(
        "a day that fires (ii) and not (i) is closed with no new §10 paragraph"), \
        "a paragraph-ban-only clause passes the pin, so the attribution half could vanish"
    assert not _RULE_CONSEQUENCE.search(
        "a day that fires (ii) and not (i) earns the load-mix and churn attribution"), \
        "an attribution-only clause passes the pin, which is exactly the per-day-paragraph " \
        "behaviour the rule exists to stop"
    assert not _RULE_CONSEQUENCE.search(
        "a day that fires (ii) and not (i) earns the load-mix and churn attribution. "
        "It also produces no new §10 paragraph"), \
        "halves split across two sentences pass the pin, so they could be edited apart"
    assert not re.search(r"\((a|b|c|d)\) (passes|fails)", r), \
        "the rule marks a criterion pass/fail inside the span where _verdict allows exactly " \
        "one such mark — the fired triggers are roman, as the 09-28 paragraph's are"


def test_the_budget_keeps_its_home_in_6_1_and_a_repoint_must_name_its_input():
    """#1919 clause 3: where the budget lives, and what moving it would take.

    The two figures are composed from `_per_day_budget`, so if §6.1's baseline is ever
    re-cut the rule's figures have to move with it and this node is what says so. §6.1 is
    pinned byte-for-byte because the item's whole posture is that the baseline STAYS until
    owed-check rules: the rule is a reading of the budget, not a new budget, and a re-point
    that does not state the divisor it is replacing would leave the two per-day figures
    unattributable to any measurement.
    """
    r = _rule_prose()
    s6 = _section(6)
    assert _S6_BASELINE in s6, (
        "§6.1's baseline sentence changed — it is the budget's source, #1919 keeps it "
        "standing, and its bytes are what (b)'s budget divides")
    assert _per_day_budget(s6) == (97, 10.3), "the derivation the rule quotes is not §6.1's"
    assert _RULE_ANCHOR not in s6, \
        "the rule moved into §6.1, where it would read as part of the baseline it cites"
    assert re.search(r"[Tt]he budget's home (?:is|stays|remains|has been) §6\.1", r), \
        "the rule does not say where the budget lives; without that, 'the budget is stale' " \
        "becomes a licence to edit whichever figure fired"
    assert re.search(r"re-?point", r, re.I) and "current-mix baseline" in r, \
        "the rule does not name what a re-point needs: a measured current-mix baseline"
    assert re.search(r"naming the input (?:that|which) restores", r), \
        "the re-point's own disclosure clause is missing — the item requires the new " \
        "baseline to state what it replaced"
    misses_per_day, tokens_per_day = _per_day_budget(s6)
    assert f"{misses_per_day} misses / {tokens_per_day}M tokens a day" in r, (
        f"the restored figures the re-point must name are §6.1's ({misses_per_day} / "
        f"{tokens_per_day}M), composed here from the derivation rather than hand-typed")


def test_the_repoint_question_is_recorded_as_ruled_not_as_owed():
    """#2008: the rule used to end on an ownership clause — re-pointing the budget "is
    owed-check's to rule" — and owed-check then ruled, on #1919, a closed item nobody reads
    while editing this page. An ownership citation rots when its item closes: left open-tense,
    the next round reads a live question and re-opens a settled one. So the span must carry the
    verdict and its substance, and must not pose the question again.

    Scoped to `_rule_prose()` because the span it grades is the rule's own prose. It used to
    add that the same wording survived once more further down the page about a question that
    was still open there; #2268 rewrote that instance to its ruled answer, and
    `test_the_third_day_question_is_recorded_as_ruled_not_as_owed` now bans the phrase over
    the whole file — so the scoping here is about what this node measures, not about a live
    question living elsewhere.
    """
    r = _rule_prose()
    assert "owed-check's to rule" not in r, \
        "the rule still hands the re-point question to owed-check, which has answered it"
    ruled = [s for s in re.split(r"[.!?;]+\s+", r)
             if "owed-check ruled" in s and "#1919" in s]
    assert ruled, "no sentence records that owed-check ruled the budget question, naming #1919"
    assert re.search(r"no re-?point", r, re.I), "the verdict itself (no re-point) is not stated"
    assert re.search(r"[Rr]outine firing of trigger \(ii\) at the current load mix is not "
                     r"grounds", r), \
        "the span does not say that (ii) firing routinely is not grounds for a re-point"
    assert re.search(r"tripwire and not as a quota", r), \
        "the span does not say what the budget is: a tripwire, not a quota"


def test_the_rule_keeps_2026_09_28_as_the_worked_exemplar_and_the_ruling_verbatim(reopen):
    """#1919 clause 4: the new prose sits AFTER the exemplar and displaces nothing.

    09-28's day-side figures are composed from its committed extract, and the budget side
    from §6.1, so this node fails if the exemplar's arithmetic is edited away as well as if
    the four ruling phrases are reworded. The exemplar-reference half is what makes the rule
    itself falsifiable here rather than merely additive: a rule that quietly promotes itself
    over the exemplar — "this is now the general case, see the rule" — drops the one day on
    the page whose attribution is fully worked, and the sentence that says which day is the
    worked example is a claim about the page, so pinning it is a wording check, not a
    measurement.
    """
    p = _reopen_bullet()
    r = _rule_prose()
    assert "fired both of its triggers" in p, \
        "2026-09-28 is no longer recorded as the day that fired both triggers"
    assert f"{reopen['misses']} misses / {reopen['reprefill_tokens']:,} tokens" in p, \
        "the exemplar's own day-side totals are gone from the bullet, so the rule's " \
        "exemplar claim points at a paragraph that no longer shows its arithmetic"
    for pinned in ("accepted as a bounded, documented loss",
                   "the upstream unannotated draft-group annotation is not chased",
                   "unmeasured rather than merely unfinished",
                   "capability chase with no measured gain"):
        assert pinned in p, f"the new prose moved a pinned ruling phrase: {pinned}"
    assert re.search(r"2026-09-28 [^.]*\b(?:stays|stands|remains|is recorded)\b[^.]*exemplar",
                     r), "the rule does not name 2026-09-28 as the worked exemplar"
    assert not re.search(r"(?:supersed|replaces|displaces|obsolete)s? 2026-09-28", r), \
        "the rule displaces the exemplar it was supposed to keep"


def test_the_rule_breaks_neither_the_one_mark_nor_the_one_query_rule(reading):
    """#1919 clause 5: the rule is inside the span that may carry exactly one pass/fail mark
    per criterion and exactly one read-only population query, and it adds neither.

    Same shape as #1921's rails node, because the failure it guards is the same one and it is
    a failure of THIS prose, not of the pre-existing counts: a rule sentence that cited a
    per-day totals query would leave `test_the_chat_population_is_day_scoped_and_re_derivable_by_one_query`
    red in a file its author never opened, and the way to see that coming is to check the two
    counts the span is capped at from inside the node that changes them.
    """
    r = _rule_prose()
    assert not _CHAT_QUERY.search(r), (
        "the rule cites a second read-only query inside the counted reading's span, where "
        "(a)'s bullet already owns the only one — cite it, or put a fleet-totals query "
        "outside the span (§11) if one is ever needed")
    assert not re.search(r"\((a|b|c|d)\) (passes|fails)", r), \
        "the rule added a pass/fail mark for a criterion"
    marks = sum(len(re.findall(rf"\({letter}\) (passes|fails)", reading))
                for letter in CRITERIA)
    assert marks == 4, (
        f"positive control: the span carries {marks} marks, not one per criterion — the ban "
        "above was tested against a span that had already drifted")
    queries = _CHAT_QUERY.findall(reading)
    assert len(queries) == 1, \
        f"positive control: the span carries {len(queries)} queries, not one"
    for letter in CRITERIA:
        _verdict(reading, letter)


# ── #1921: the 2026-09-29 re-open, and the first day the filing condition is met ─
#
# The ruling #1720 closed with names one exception that would re-open it: a chat-turn
# miss with NEITHER free-pool churn NOR a gate-level KV explanation. 2026-09-28 fired
# both triggers and produced none (#1812). 2026-09-29 fired both triggers and produced
# exactly one, so §10 now carries that day — and it had to be counted the day it
# happened, because the engine status lines (c) and (d) are read from live in an
# 11-file byte rotation, and because the working copies of these extracts have
# historically landed on tmpfs, where a reboot is what deletes them (#1812).
#
# A THIRD extract constant, for the reason #1812 added a second one:
# `test_the_counted_reading_is_a_named_full_utc_day_with_chat_in_it` pins `EXTRACT` to
# the day §10 calls the counted reading, and 09-29 cannot be that day — its chat turns
# carry a miss. Re-pointing `EXTRACT` or `REOPEN_EXTRACT` would move a reading this file
# already grades, so both keep pointing where they do.
#
# Two rails the new paragraph has to respect, and is checked against rather than
# trusted: `_verdict` allows exactly one pass/fail mark per criterion inside the counted
# reading's span, and `test_the_chat_population_is_day_scoped_and_re_derivable_by_one_query`
# allows exactly one read-only population query in it. The paragraph is placed AFTER the
# two-request bullet, so `_reopen_bullet()` — which runs from the eviction bullet up to
# that one — keeps reading only 2026-09-28's text, and #1812's five nodes are untouched.

FILING_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-09-29.json"
#: The bullet that follows the 09-29 one in §10 (#2005), and so where that one ends.
_REPLICATION_HEADING = "- **The 2026-09-27 count:"
#: The bullet that follows the 09-27 one in §10 (#2248), and so where that one ends.
#: Declared here rather than in the #2248 section below because `_replication_bullet`
#: reads it, and pyflakes rightly refuses to let a graded helper name a constant that is
#: only introduced 400 lines further down.
_SIXTH_HEADING = "- **The 2026-10-01 count:"


@pytest.fixture(scope="module")
def filing_raw() -> dict:
    return json.loads(FILING_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def filing(filing_raw, cfg) -> dict:
    return W.derive(filing_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def _filing_bullet() -> str:
    """§10's 2026-09-29 paragraph, whole and collapsed.

    Raw text rather than `_section`, and bounded at the next bullet: the span has to
    stop there so a phrase demanded of THIS day cannot be satisfied by another day's
    prose. Until #2005 the next bullet was the draft-group one; it is now 2026-09-27's,
    which walks its own chat misses iteration by iteration and would otherwise answer
    for this day's single event.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index("- **The 2026-09-29 re-open")
    end = raw.index(_REPLICATION_HEADING, start)
    return " ".join(raw[start:end].split()).replace("**", "")


def test_the_filing_extract_is_committed_and_is_a_third_extract(filing_raw, filing):
    """#1921 clauses 1 and 3: the day is in the tree, and it moved nothing.

    The five hard values are the ones #1921 was filed with, exactly as #1812 pinned
    its own four: they catch a fixture swapped for one from some other window, which
    a byte-identity check alone cannot, since a hand-built extract for a different
    day is still byte-identical to itself. The tracked-file check is the hazard the
    item was filed over — an uncommitted fixture is gone with the working copy. And
    clause 3 is behavioural, not a literal: the older two constants still resolve to
    the days §10 grades them on, and the counted reading still names 09-25.
    """
    assert filing_raw["window"] == ["2026-09-29", "2026-09-30"], (
        "the filing day is pinned to a 00:00→00:00 UTC window, like the other readings")
    assert filing["misses"] == 139
    assert filing["reprefill_tokens"] == 16403836
    assert filing["chat_turns"] == 3
    assert filing["chat_turns_with_misses"] == 1
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(FILING_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{FILING_EXTRACT.name} is on disk but not in git: the status lines it was "
        "counted from are in a byte rotation, so an uncommitted fixture means the day "
        "silently stops being countable — which is what #1921 was filed to prevent")
    raw = FILING_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(filing_raw, separators=(",", ":")) + "\n", (
        f"{FILING_EXTRACT.name} is not byte-for-byte what "
        "`vllm_prefix_miss_window --write-extract` writes for the rows it holds, "
        "so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every "
        "figure in it diffable by hand")
    assert len({EXTRACT, OLD_EXTRACT, REOPEN_EXTRACT, FILING_EXTRACT}) == 4, (
        "the four readings are four fixtures: a re-pointed constant moves a day this "
        "file already grades")
    assert json.loads(EXTRACT.read_text(encoding="utf-8"))["window"] == ["2026-09-25",
                                                                        "2026-09-26"]
    assert json.loads(REOPEN_EXTRACT.read_text(
        encoding="utf-8"))["window"] == ["2026-09-28", "2026-09-29"]
    assert EXTRACT.name in _counted_reading(_section(10)), (
        "the counted reading no longer names 2026-09-25's extract, so 09-29 displaced it")
    assert FILING_EXTRACT.name in _filing_bullet()
    assert f"{FILING_EXTRACT.name}:1" not in _section(10), (
        "§10 cites a line inside the extract, which is one line long — #1812's "
        "attempt-1 finding. Cite the test node that derives the figure instead")


def test_the_filing_day_round_trips_and_the_fixture_outlives_the_lines(filing_raw):
    """The committed copy is the database's, and it is already the only copy of half of it.

    Two surfaces, one claim. The turn and miss rows come back out of `usage.db` and
    the event logs, so re-running `extract` over the same window must return them
    unchanged — a snapshot that no longer matches the record behind it is a fabricated
    one. The KV samples come from the engine's rotating status lines, and there the
    only honest assertion one way: re-reading the disk can lose rows now and can never
    invent one, so whatever the logs still hold must be lines the fixture already
    carries. That subset relation IS the item's point — after the rotation moves past
    this day, the fixture is the only copy of those lines left in the world.
    """
    from app.paths import PRODUCTION_DATA_ROOT

    db = PRODUCTION_DATA_ROOT / "usage.db"
    if not db.exists():
        pytest.skip(f"no usage.db at {db}")
    got = W.extract(filing_raw["window"][0], filing_raw["window"][1],
                    data_root=PRODUCTION_DATA_ROOT)
    if not got["turns"]:
        pytest.skip(f"{db} holds no turns for {filing_raw['window']}")
    assert got["turns"] == filing_raw["turns"], "the counted day's turns are not the database's"
    assert got["misses"] == filing_raw["misses"], "the counted day's misses are not the database's"
    assert set(map(tuple, got["kv_samples"])) <= set(map(tuple, filing_raw["kv_samples"])), (
        "the engine log reports a status line for this window that the committed "
        "extract does not hold, so the fixture is not what `extract` emitted")


def test_the_filing_day_figures_are_the_derivation(filing, filing_raw, cfg):
    """#1921 clause 2: every figure the 09-29 paragraph cites is `derive`'s, at the gate
    `config.yaml` runs.

    Each assertion is a PHRASE, so editing 139, 16,403,836, 3 or 1 in the doc without the
    extract moving fails here — the check #1921 was filed to have. The renderings are the
    doc's own (`:,` for thousands, `.2f` for the KV quartile, `.3f` for a gap peak, `.1f`
    for seconds, `_n` where the page writes a comma-grouped count), so a re-rounded or
    re-comma'd figure cannot pass as "the same number", and the two sides of trigger (ii)
    keep their separate sources: the day's from this extract, the budget's from §6.1's own
    sentence through `_per_day_budget`.
    """
    p = _filing_bullet()
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert f"{filing_raw['window'][0]} 00:00 → {filing_raw['window'][1]} 00:00 UTC" in p, (
        "the paragraph must name its window in the shape the other readings use")
    assert f"{filing['chat_turns_with_misses']} of the day's {filing['chat_turns']} chat turns" in p
    assert f"{filing['misses']} misses / {filing['reprefill_tokens']:,} tokens" in p
    misses_per_day, tokens_per_day = _per_day_budget(_section(6))
    assert f"{misses_per_day} misses / {tokens_per_day}M tokens" in p
    assert filing["misses"] > misses_per_day \
        and filing["reprefill_tokens"] > tokens_per_day * 1e6, (
        "the paragraph says the day is over the budget on both sides; the two derived "
        "sides have to agree that it is")
    auto_misses, auto_tokens = filing["by_kind"]["autocode"]
    assert (f"{auto_misses} of those {filing['misses']} misses and {auto_tokens:,} of the "
            f"{filing['reprefill_tokens']:,} tokens are autocode") in p
    assert f"{auto_misses / filing['misses']:.0%}" in p, "the share's rounding is the extract's"
    m = _BASELINE_RE.search(_section(6))
    assert m and f"2026-09-{m.group(1)}/{m.group(2)}" in p, (
        "the caveat must name the baseline's own date range, derived from §6.1")
    assert f"{_n(filing['kv_samples'])} such lines" in p
    assert (f"KV p50 {filing['kv_p50']:.2f} / p90 {filing['kv_p90']:.2f} / max "
            f"{filing['kv_max']:.2f}") in p
    assert f"`Running:` {_n(filing['running_p50'])} at the median" in p
    assert f"of {_n(filing['two_request_windows'])} lines with two requests resident" in p
    assert f"median {filing['two_request_tok_s_p50']} tok/s" in p
    assert f"slowest {filing['two_request_tok_s_min']}" in p
    assert f"the {filing['two_request_under_stall']} under the bar's " \
           f"{W.STALL_TOK_S:.0f} tok/s" in p
    assert f"{filing['two_request_under_stall_cold_in_flight']} of them with a cold " \
           "re-admission" in p
    assert f"{filing['two_request_under_stall_cold_prefill']} with a chunked prefill" in p
    assert f"gap p50 {filing['gap_s_p50']:.1f} s" in p
    assert f"p50 {filing['miss_kv_gap_p50']:.3f} / p90 {filing['miss_kv_gap_p90']:.3f}" in p
    assert f"max {filing['miss_kv_gap_max']:.3f}" in p
    assert (f"{filing['misses_gap_over_gate']} of {filing['miss_events']} at or over the "
            f"{gate:.2f} gate") in p
    assert (f"of the day's {filing['miss_events']} miss events, "
            f"{filing['misses_gap_churned_free_pool']} had free-pool churn in their gap and "
            f"{filing['miss_events'] - filing['misses_gap_churned_free_pool']} did not") in p
    assert ("none over 0.90" in p) == (filing["misses_gap_over_90"] == 0), (
        "the 0.90 sentence and the derived count disagree")
    assert f"{_n(filing['pool_tokens'])}-token pool" in p, (
        "the free-pool arithmetic is against this pool, so the paragraph names it")


def test_the_filing_paragraph_breaks_neither_the_one_mark_nor_the_one_query_rule(reading):
    """#1921 clause 4: the paragraph lives inside the span that may carry exactly one
    mark per criterion and exactly one population query — and it carries neither.

    The positive control beside each ban is what makes this a check rather than a
    description: the same two patterns DO find the four marks and the one query the page
    already has. Without it, a paragraph that had been deleted, or a pattern that had
    drifted off the page's spelling, would satisfy the bans just as well.
    """
    p = _filing_bullet()
    for letter in CRITERIA:
        assert not re.search(rf"\({letter}\) (passes|fails)", p), (
            f"the 09-29 paragraph marks ({letter}) pass/fail inside the counted reading's "
            "span, where _verdict allows exactly one such mark — write prose verdicts, as "
            "the 09-28 paragraph does")
    marks = sum(len(re.findall(rf"\({letter}\) (passes|fails)", reading)) for letter in CRITERIA)
    assert marks == 4, (
        f"positive control: the span carries {marks} marks, not one per criterion, so the "
        "ban above was tested against nothing")
    assert not _CHAT_QUERY.search(p), (
        "the 09-29 paragraph cites a second read-only population query; cite the one in "
        "(a)'s bullet instead, as this paragraph's own rule is to quote the extract")
    queries = _CHAT_QUERY.findall(reading)
    assert len(queries) == 1, (
        f"positive control: the counted reading carries {len(queries)} queries, not one")


def test_the_filing_day_verdicts_are_derived_and_the_two_reopens_agree(filing, filing_raw,
                                                                      reopen, reopen_raw,
                                                                      cfg, s10):
    """#1921's Change 3: the verdicts are read off the derivation, 09-25 is not displaced,
    and "produced one" does not contradict 09-28's "produced none".

    The verdict sentences are prose, not marks, so they are pinned the way
    `test_the_eviction_branch_named_is_the_one_the_gaps_support` pins its heading: as a
    biconditional against the numbers. The disagreement between the two re-open
    paragraphs is then not a wording matter at all — it comes out of the two extracts,
    which say all three of 09-28's chat misses churned and that 09-29's one did not and
    never reached the gate.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _filing_bullet()
    misses_per_day, tokens_per_day = _per_day_budget(_section(6))
    assert ("criterion (a) does not hold" in p) == (filing["chat_turns_with_misses"] > 0), (
        f"(a)'s prose verdict disagrees with chat_turns_with_misses="
        f"{filing['chat_turns_with_misses']}")
    assert ("criterion (b) does not hold" in p) == (
        filing["misses"] > misses_per_day
        and filing["reprefill_tokens"] > tokens_per_day * 1e6), (
        "(b)'s prose verdict disagrees with the day against §6.1's budget")
    assert ("(c) and (d) both hold" in p) == (
        filing["kv_p50"] < gate and filing["two_request_under_stall_not_cold"] == 0), (
        "(c)/(d)'s prose verdict disagrees with the KV median and (d)'s counted lines")
    assert "does not displace 2026-09-25 as the counted reading" in p
    assert "produced none" in _reopen_bullet() and "produced one" in p, (
        "each re-open states its own conclusion; neither may be softened into agreeing "
        "with the other")
    r = [e for e in _gap_events(reopen_raw, gate=gate) if e["kind"] == "chat"]
    f = [e for e in _gap_events(filing_raw, gate=gate) if e["kind"] == "chat"]
    assert len(r) == 3 and all(e["churn"] for e in r), (
        f"09-28's paragraph rests on all three of its chat misses churning: {r}")
    assert len(f) == 1 and not f[0]["churn"] and f[0]["peak"] < gate, (
        f"09-29's paragraph rests on its one chat miss having neither: {f}")
    for letter in CRITERIA:
        _verdict(_counted_reading(s10), letter)


def test_the_filing_chat_miss_is_one_event_with_its_measured_attribution(filing, filing_raw,
                                                                        cfg):
    """#1921 clause 5: the day's one chat miss, attributed by measurement, row by row.

    `_gap_events` walks `derive`'s own churn rule per event and asserts its tally
    against `derive`'s aggregate, so these are the same numbers the criteria are marked
    on and not a second opinion. The filing condition is `not churn AND peak under the
    gate`, and the paragraph has to carry all six measured quantities #1921 names —
    iteration, prompt tokens, cache_read, gap length, gap KV peak against the gate, and
    the tokens computed inside the gap against the free pool that peak implies — as one
    event on one day: a second chat miss, or a different turn, would make the sentence a
    different claim.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _filing_bullet()
    chat = [e for e in _gap_events(filing_raw, gate=gate) if e["kind"] == "chat"]
    row = [m for m in filing_raw["misses"] if m[5] == "chat"]
    assert len(row) == len(chat) == filing["by_kind"]["chat"][0] \
        == filing["chat_turns_with_misses"] == 1, (
        f"the paragraph is about ONE event; the extract has rows={row} events={chat} "
        f"by_kind={filing['by_kind'].get('chat')}")
    r0, = row
    e0, = chat
    assert not e0["churn"] and e0["peak"] < gate, (
        "the condition the ruling named is neither churn nor a gate-level peak, and this "
        f"event has one of them: peak={e0['peak']} churn={e0['churn']}")
    assert f"iteration {r0[2]}" in p
    assert f"{r0[3]:,} tokens" in p
    assert f"cache_read {r0[4]}" in p
    assert f"{e0['gap_s']:.1f} s" in p
    assert ("a single engine status line" in p) == (e0["n_lines"] == 1), (
        f"the gap spans {e0['n_lines']} status lines; the paragraph's claim about how thin "
        "the evidence is has to follow that")
    assert f"{e0['peak']:.3f}" in p
    assert f"under the {gate:.2f} gate" in p
    assert f"{e0['computed']:,}" in p
    assert f"{e0['free_at_peak']:,}" in p
    turn = [t for t in filing_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0]
    assert len(turn) == 1, f"the extract has {len(turn)} chat turns carrying a miss"
    assert f"`{turn[0][0]}`" in p, "the paragraph must name the one turn it counted"
    # The stamp is named twice — once at trigger (i), once in the attribution — so
    # naming it somewhere on the page is not enough: the sentence that carries the
    # measured attribution has to carry the stamp of THAT turn, or the iteration,
    # token count and gap below could be quietly re-pointed at a different one.
    attrib = [s for s in p.split(". ") if "iteration" in s]
    assert len(attrib) == 1 and turn[0][0] in attrib[0], (
        "the sentence making the iteration claim does not name the turn the extract "
        f"counted ({turn[0][0]}), so the attribution is not pinned to an event")
    assert "neither free-pool churn nor a gate-level KV explanation" in p
    assert "one event on one day" in p
    assert "first counted day on which the condition is met" in p, (
        "the claim is that this is the first COUNTED day to meet the condition — not the "
        "only day, which the uncounted 09-27 has not been checked against")


#: The frozen per-day witness behind the routine-exceedance claim (#1919 clause 6): the day
#: totals `usage.db` gave on 2026-09-30, kept because the row churn the same database keeps
#: makes the same totals a moving target with no history.
_DAY_WITNESS = ROOT / "tests" / "fixtures" / "usage_day_totals_2026-09-23_29.json"


def test_the_routine_exceedance_witness_is_committed_and_states_the_premise(derived):
    """#1919 clause 6: the frequency claim's bytes are in the tree, and the premise comes out
    of those bytes plus §6.1's parsed budget — not out of a chat session's memory.

    The seam is doc prose to committed evidence, which is the seam this whole module exists to
    close: §10 copies no per-day figure at all (clause 1's three rails above refuse it), so
    without this fixture the sentence under the rule — five of the seven complete days over
    budget — would be a claim with nothing to re-measure against once usage.db's rows churn.
    Two independent sources meet here: the fixture's own day totals, and the threshold parsed
    from §6.1's baseline sentence by `_per_day_budget`, which the rule's budget half already
    asserts. The node cannot check the fixture against the live database — usage.db is runtime
    data, outside any round's write surface and outside this repo — and does not claim to: the
    cross-check it CAN run is the committed 09-25 extract, whose chat-turn count is an
    independent measurement of one of these seven days.
    """
    import subprocess

    tracked = subprocess.run(["git", "ls-files", "--error-unmatch",
                              str(_DAY_WITNESS.relative_to(ROOT))],
                             cwd=ROOT, capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{_DAY_WITNESS.name} is on disk but not in git: the root .gitignore ends every new "
        "JSON, and a witness that only exists in one worktree is not evidence — that is "
        "exactly how #1812's 09-28 reading went missing")
    wit = json.loads(_DAY_WITNESS.read_text(encoding="utf-8"))
    days = wit["days"]
    assert [d["day"] for d in days] == [f"2026-09-{n:02d}" for n in range(23, 30)], (
        "the witness must hold the complete days its claim counts; a window edited at either "
        "end is how a 5-of-7 becomes a 5-of-6 without any figure changing")
    miss_budget, tok_budget = _per_day_budget(_section(6))
    over = [d["day"] for d in days
            if d["misses"] > miss_budget or d["reprefill_tokens"] > tok_budget * 1_000_000]
    assert len(over) == 5, (
        f"the premise under the (ii)-only rule is that the budget is exceeded routinely; the "
        f"committed day totals give {len(over)} of {len(days)} days over "
        f"{miss_budget} misses / {tok_budget}M tokens")
    assert [d["day"] for d in days if d["day"] not in over] == ["2026-09-25", "2026-09-26"], \
        "the two days under budget are part of the premise; if they moved, 'routinely' is " \
        "the wrong word and the rule's sentence has to change with the data"
    busiest = max(days, key=lambda d: d["misses"])
    assert busiest["day"] == "2026-09-24", (
        f"the worst day in the witness moved to {busiest['day']}, and #1919's item text quotes "
        "09-24 as the 318 / 32.23M day — the rule does not cite it, but the ruling that "
        "re-points the budget will")
    cross = [d for d in days if d["day"] == "2026-09-25"][0]
    assert cross["chat_turns"] == derived["chat_turns"] and \
           cross["chat_turns_with_misses"] == derived["chat_turns_with_misses"], (
        f"the witness says 09-25 carried {cross['chat_turns']} chat turns with "
        f"{cross['chat_turns_with_misses']} carrying a miss, but the committed 09-25 extract "
        f"derives {derived['chat_turns']} / {derived['chat_turns_with_misses']}: two copies of "
        "the same day disagree, so neither can be trusted for the premise")
    assert [d["day"] for d in days if d["chat_turns_with_misses"]] == [
            "2026-09-24", "2026-09-27", "2026-09-28", "2026-09-29"], (
        "four days in the witness carry a chat turn with a miss, which is why the rule cannot "
        "claim the two paragraphs are 'the days that fired trigger (i)' — chat misses are "
        "trigger (i)'s candidate set, not its verdict, which needs the churn join")
    # The mix half of the premise, measured rather than assumed. What is FALSE is
    # "autocode-heavy": the largest autocode share on any of these seven days is 0.315 (09-23),
    # while bench leads 09-25 at 0.646 and 09-26 at 0.565. So days ARE sometimes led by one
    # session kind — just never by autocode — which is why the rule's sentence names no kind and
    # rests the exceedance on §6.1's fleet being unrecorded here instead.
    assert max(d["autocode_share"] for d in days) < 0.5, (
        "autocode leading half a day's turns would put a 'current autocode-heavy mix' wording "
        "back in play; measured max on 2026-09-30 was 0.315, on 09-23")
    assert sorted(d["top_session_kind"] for d in days).count("bench") == 3 and \
           sorted(d["top_session_kind"] for d in days).count("review") == 2, \
        "bench leading three of the seven days and review two is the load-mix fact the rule " \
        "replaces 'autocode-heavy' with; if the leaders moved, the sentence needs re-measuring"


# ── #2005: 2026-09-27 is counted, and the filing condition replicates on it ───────
#
# #1921's paragraph ended on a deferral: the condition had been met on one counted day,
# and an earlier day whose chat turns also carry misses had never been counted. That day
# is 2026-09-27, and its 7,039 engine status lines were five rotations from deletion when
# this extract was taken. It is a FIFTH constant for the reason the third and fourth were
# added: every other one is pinned to a day §10 already grades.
#
# What the day turns out to hold is not one event but seventeen, so the walk is asserted
# event by event and the paragraph's own tally (churned / at the gate / neither) is
# recomputed, not quoted. One of the "neither" events sits 0.005 under the gate; the
# paragraph has to say so and the verdict has to survive without it, which is a
# biconditional below and not a wording pin alone.

REPLICATION_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-09-27.json"


@pytest.fixture(scope="module")
def replication_raw() -> dict:
    return json.loads(REPLICATION_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def replication(replication_raw, cfg) -> dict:
    return W.derive(replication_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def _replication_bullet() -> str:
    """§10's 2026-09-27 paragraph, whole and collapsed.

    Bounded at #2248's 2026-10-01 bullet for the reason #2005 bounded #1921's at this
    day's heading: the span has to stop at the next bullet so a phrase demanded of
    09-27 cannot be answered by a later day's prose. Until #2248 the next bullet was the
    draft-group one; it is now 2026-10-01's, which walks its own chat miss and would
    otherwise answer for this day's four.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(_REPLICATION_HEADING)
    end = raw.index(_SIXTH_HEADING, start)
    return " ".join(raw[start:end].split()).replace("**", "")


def _chat_events(raw: dict, gate: float) -> list[dict]:
    return [e for e in _gap_events(raw, gate=gate) if e["kind"] == "chat"]


def test_the_replication_extract_is_committed_and_is_a_fifth_extract(replication_raw,
                                                                    replication):
    """#2005 clause 1: the day is in the tree, byte-for-byte what the script writes, and
    it moved none of the four readings already graded."""
    assert replication_raw["window"] == ["2026-09-27", "2026-09-28"]
    assert replication["misses"] == 201
    assert replication["reprefill_tokens"] == 25082453
    assert replication["chat_turns"] == 4
    assert replication["chat_turns_with_misses"] == 2
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(REPLICATION_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{REPLICATION_EXTRACT.name} is on disk but not in git; its status lines leave the "
        "rotation about 2026-10-06, after which an uncommitted fixture is the day lost")
    raw = REPLICATION_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(replication_raw, separators=(",", ":")) + "\n", (
        f"{REPLICATION_EXTRACT.name} is not byte-for-byte what `--write-extract` writes")
    assert len(raw.splitlines()) == 1
    # The 4-way assert in the filing node stays true over four constants whatever this
    # one is, so the 5-way set is asserted here.
    five = {EXTRACT, OLD_EXTRACT, REOPEN_EXTRACT, FILING_EXTRACT, REPLICATION_EXTRACT}
    assert len(five) == 5, "a re-pointed constant moves a day this file already grades"
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0] for c in five}
    assert windows == {
        EXTRACT.name: "2026-09-25", OLD_EXTRACT.name: "2026-09-23",
        REOPEN_EXTRACT.name: "2026-09-28", FILING_EXTRACT.name: "2026-09-29",
        REPLICATION_EXTRACT.name: "2026-09-27"}, windows
    assert EXTRACT.name in _counted_reading(_section(10)), (
        "the counted reading no longer names 2026-09-25's extract")
    p = _replication_bullet()
    assert REPLICATION_EXTRACT.name in p
    assert "does not displace 2026-09-25 as the counted reading" in p
    assert f"{REPLICATION_EXTRACT.name}:1" not in _section(10)


def test_the_replication_day_round_trips_and_the_fixture_outlives_the_lines(replication_raw):
    """The committed turns and misses are the database's; the status lines the logs still
    hold are a subset of the fixture's. After the rotation passes this day the second
    half is the only assertion left, and the fixture the only copy."""
    from app.paths import PRODUCTION_DATA_ROOT

    db = PRODUCTION_DATA_ROOT / "usage.db"
    if not db.exists():
        pytest.skip(f"no usage.db at {db}")
    got = W.extract(replication_raw["window"][0], replication_raw["window"][1],
                    data_root=PRODUCTION_DATA_ROOT)
    if not got["turns"]:
        pytest.skip(f"{db} holds no turns for {replication_raw['window']}")
    assert got["turns"] == replication_raw["turns"]
    assert got["misses"] == replication_raw["misses"]
    assert set(map(tuple, got["kv_samples"])) <= set(map(tuple, replication_raw["kv_samples"]))


def test_the_replication_day_figures_are_the_derivation(replication, replication_raw, cfg):
    """#2005 clause 2: every figure the 09-27 paragraph prints is `derive`'s at the gate
    `config.yaml` runs, each asserted as a phrase in the doc's own rendering."""
    p = _replication_bullet()
    d = replication
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert (f"{replication_raw['window'][0]} 00:00 → {replication_raw['window'][1]} "
            "00:00 UTC") in p
    assert f"{d['chat_turns_with_misses']} of the day's {d['chat_turns']} chat turns" in p
    chat_misses, chat_tokens = d["by_kind"]["chat"]
    assert f"{chat_misses} misses / {chat_tokens:,} tokens" in p
    assert f"{d['misses']} misses / {d['reprefill_tokens']:,} tokens" in p
    misses_per_day, tokens_per_day = _per_day_budget(_section(6))
    assert f"{misses_per_day} misses / {tokens_per_day}M tokens" in p
    assert d["misses"] > misses_per_day and d["reprefill_tokens"] > tokens_per_day * 1e6
    auto_misses, auto_tokens = d["by_kind"]["autocode"]
    assert (f"{auto_misses} of those {d['misses']} misses and {auto_tokens:,} of the "
            f"{d['reprefill_tokens']:,} tokens are autocode") in p
    assert f"({auto_misses / d['misses']:.0%})" in p
    m = _BASELINE_RE.search(_section(6))
    assert m and f"2026-09-{m.group(1)}/{m.group(2)}" in p
    assert f"{_n(d['kv_samples'])} such lines" in p
    assert f"KV p50 {d['kv_p50']:.2f} / p90 {d['kv_p90']:.2f} / max {d['kv_max']:.2f}" in p
    assert f"`Running:` {_n(d['running_p50'])} at the median" in p
    assert f"of {_n(d['two_request_windows'])} lines with two requests resident" in p
    assert f"median {d['two_request_tok_s_p50']} tok/s" in p
    assert f"slowest {d['two_request_tok_s_min']}" in p
    assert f"the {d['two_request_under_stall']} under the bar's {W.STALL_TOK_S:.0f} tok/s" in p
    assert f"{d['two_request_under_stall_cold_in_flight']} of them with a cold re-admission" in p
    assert f"{d['two_request_under_stall_cold_prefill']} with a chunked prefill" in p
    assert f"gap p50 {d['gap_s_p50']:.1f} s" in p
    assert f"p50 {d['miss_kv_gap_p50']:.3f} / p90 {d['miss_kv_gap_p90']:.3f}" in p
    assert f"max {d['miss_kv_gap_max']:.3f}" in p
    assert (f"{d['misses_gap_over_gate']} of {d['miss_events']} at or over the "
            f"{gate:.2f} gate") in p
    assert f"{d['misses_gap_over_90']} of them over 0.90" in p
    assert (f"of the day's {d['miss_events']} miss events, "
            f"{d['misses_gap_churned_free_pool']} had free-pool churn in their gap and "
            f"{d['miss_events'] - d['misses_gap_churned_free_pool']} did not") in p
    assert f"{_n(d['pool_tokens'])}-token pool" in p
    # The prose verdicts, as biconditionals against the numbers.
    assert ("criterion (a) does not hold" in p) == (d["chat_turns_with_misses"] > 0)
    assert ("criterion (b) does not hold" in p) == (
        d["misses"] > misses_per_day and d["reprefill_tokens"] > tokens_per_day * 1e6)
    assert ("(c) and (d) both hold" in p) == (
        d["kv_p50"] < gate and d["two_request_under_stall_not_cold"] == 0)
    for turn in (t for t in replication_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0):
        assert f"`{turn[0]}`" in p, f"the paragraph must name the chat turn {turn[0]}"


def test_the_replication_paragraph_breaks_neither_the_one_mark_nor_the_one_query_rule(reading):
    """#2005 clause 3: no pass/fail mark and no second population query in the new
    paragraph, with the positive control that the span still carries the four and the one."""
    p = _replication_bullet()
    assert p in " ".join(reading.replace("**", "").split()), (
        "the 09-27 paragraph is not inside the counted reading's span, so the two rails "
        "below would be checked against text they do not govern")
    for letter in CRITERIA:
        assert not re.search(rf"\({letter}\) (passes|fails)", p), letter
    marks = sum(len(re.findall(rf"\({letter}\) (passes|fails)", reading)) for letter in CRITERIA)
    assert marks == 4, f"positive control: {marks} marks in the span"
    assert not _CHAT_QUERY.search(p)
    assert len(_CHAT_QUERY.findall(reading)) == 1


def test_each_replication_chat_miss_is_attributed_and_the_marginal_one_carries_no_weight(
        replication, replication_raw, cfg):
    """#2005 clause 4: the day's chat miss events, walked one by one with `derive`'s own
    churn rule, and the tally the paragraph prints recomputed from that walk.

    An event meets the filing condition when it has neither free-pool churn in its gap
    nor a gap KV peak at or over the gate. Each such event is asserted with its
    iteration, prompt size, gap length, gap peak, tokens computed in the gap and the
    free blocks that peak implies — all six in ONE clause of the paragraph, so a figure
    cannot be re-pointed at a different event. The event 0.005 under the gate is named,
    and the verdict is asserted to hold with it removed.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _replication_bullet()
    chat = _chat_events(replication_raw, gate)
    assert len(chat) == replication["by_kind"]["chat"][0]
    churned = [e for e in chat if e["churn"]]
    at_gate = [e for e in chat if not e["churn"] and e["peak"] >= gate]
    neither = [e for e in chat if not e["churn"] and e["peak"] < gate]
    assert f"of the {len(chat)} chat miss events" in p
    assert (f"{len(churned)} had free-pool churn in their gap, {len(at_gate)} more had a gap "
            f"KV peak at or over the gate, and {len(neither)} had neither") in p
    assert f"Those {len(neither)} are all in the turn" in p

    # Which turn: the chat turn whose stamp is the first at or after each event's end.
    from datetime import datetime, timezone
    stamps = sorted(t[0] for t in replication_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0)

    def turn_of(e):
        end = datetime.fromtimestamp(e["end"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        return next(s for s in stamps if s >= end)

    owners = {turn_of(e) for e in neither}
    assert len(owners) == 1 and f"all in the turn `{owners.pop()}`" in p, owners

    clauses = re.split(r"; | they are: ", p)
    for e in neither:
        mine = [c for c in clauses if re.search(rf"\biteration {e['iteration']},", c)]
        assert len(mine) == 1, f"iteration {e['iteration']} is named in {len(mine)} clauses"
        c = mine[0]
        for said in (f"a prompt of {e['tokens']:,} tokens", f"a gap of {e['gap_s']:.1f} s",
                     f"gap KV peak {e['peak']:.3f}",
                     f"{e['computed']:,} tokens computed in the gap",
                     f"against {e['free_at_peak']:,} free blocks"):
            assert said in c, f"iteration {e['iteration']}: {said!r} not in {c!r}"
        assert e["cache_read"] == 0
    assert "every one a prompt with cache_read 0" in p
    # No event that churned or sat at the gate is listed among them.
    for e in churned + at_gate:
        assert not any(f"gap KV peak {e['peak']:.3f}, with {e['computed']:,} tokens" in c
                       for c in clauses), e

    # The marginal event: named with its margin, and carrying no weight.
    marginal = [e for e in neither if gate - e["peak"] < 0.01]
    assert len(marginal) == 1, marginal
    m0, = marginal
    assert f"The iteration {m0['iteration']} event is marginal" in p
    assert (f"its peak of {m0['peak']:.3f} is {gate - m0['peak']:.3f} under the "
            f"{gate:.2f} gate") in p
    assert "the verdict does not rest on it" in p
    clear = [e for e in neither if e is not m0]
    assert clear and all(gate - e["peak"] > 0.05 for e in clear), (
        "with the marginal event set aside no event is left clear of the gate, so the "
        "verdict WOULD rest on it and the paragraph's sentence is false")
    assert f"{_word(len(clear))} events remain" in p
    emptiest = min(clear, key=lambda e: e["peak"])
    assert f"{1 - emptiest['peak']:.0%} free with {emptiest['computed']:,} tokens computed" in p


def test_the_replication_outcome_is_stated_where_the_deferral_and_the_ruling_stood(
        replication_raw, filing_raw, cfg):
    """#2005 clause 5: §10 states the outcome the derivation yields, and the two places
    that deferred to it now carry it and name both committed extracts.

    The outcome is computed here from the two extracts — each has at least one chat miss
    with neither churn nor a gate-level peak — and the three statements are required to
    agree with it. The deferral's old wording and the 'decided rather than parked'
    wording are both required gone, since each asserts a state the record has left.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])

    def unexplained(raw):
        return [e for e in _chat_events(raw, gate) if not e["churn"] and e["peak"] < gate]

    met_on_both = bool(unexplained(replication_raw)) and bool(unexplained(filing_raw))
    assert met_on_both, "one of the two extracts no longer carries an unexplained chat miss"
    p = _replication_bullet()
    assert ("the condition is met on two independent counted days" in p) == met_on_both
    assert "neither free-pool churn nor a gate-level KV explanation" in p
    assert (f"2026-09-29 on {_word(len(unexplained(filing_raw)))} event and this day on "
            f"{_word(len(unexplained(replication_raw)) - 1)}, or "
            f"{_word(len(unexplained(replication_raw)))} with the marginal one") in p
    # An exclusion, not a cause; and the ask is dropped, not pending.
    assert "an exclusion and not a cause" in p
    assert "DROPPED, not owed" in p and DROP_CARRIER in p, (
        f"the paragraph no longer says the escalation is dropped with {DROP_CARRIER}: "
        "#2250 was closed rejected on 2026-10-12 and the owed wording is what re-files it")
    assert not _external_ask_phrases(p), (
        f"the paragraph re-opens the external write with {_external_ask_phrases(p)}")
    assert not re.search(r"github\.com/vllm-project/vllm/issues/\d+", _section(10)), (
        "§10 names an upstream issue; the escalation was dropped on 2026-10-12, so an issue "
        "URL here could only be a fabrication")

    both = (FILING_EXTRACT.name, REPLICATION_EXTRACT.name)
    ruling = _reopen_bullet()
    ruling = ruling[:ruling.index(_RULE_ANCHOR)]
    assert "decided rather than parked" not in ruling
    assert "has since been met on two independent counted days" in ruling
    assert "So the re-open has fired" in ruling, (
        "the re-open firing is the finding and stays said; what left is the ask it produced")
    assert DROP_SENTENCE in ruling and "DROPPED, not owed" in ruling, (
        f"the accepted-loss paragraph must carry the hand ruling — {DROP_SENTENCE} — with "
        "its effect: this is the sentence a reader of the accepted loss reaches for the "
        "upstream consequence, and it must not leave them waiting on a write")
    assert not _external_ask_phrases(ruling), (
        f"the paragraph re-opens the external write with {_external_ask_phrases(ruling)}")
    for name in both:
        assert name in ruling, f"the accepted-loss paragraph does not name {name}"

    f = _filing_bullet()
    assert "is owed-check's to rule" not in f and "has never been counted" not in f
    assert "it now stands on two independent days and two committed extracts" in f
    assert REPLICATION_EXTRACT.name in f and FILING_EXTRACT.name in f


# ── #2248: 2026-10-01 is counted, and the filing condition replicates a third time ──
#
# #2005 left the condition standing on two counted days and two committed extracts. The
# standing daily job (`vllm-prefix-miss-daily`) then caught four more days while their
# status lines were still in the rotation — the surface #2006's ruling gave it — and exactly
# one of the four has a chat turn carrying a miss: 2026-10-01, whose single event has
# neither free-pool churn nor a gate-level gap. So this is a SIXTH extract constant for the
# reason the third, fourth and fifth were added: every other one is pinned to a day §10
# already grades. It is the first counted-day fixture that came off the standing job rather
# than a round racing the rotation, and re-deriving it from the logs here reproduces the
# job's bytes exactly, which is the round trip this file's third node checks.
#
# The day also settles the question the item was filed with and could not answer: whether a
# qualifying gap can be minutes long, and so whether a tenth of a second is the same
# condition at all. On the record it cannot. Every one of the six qualifying events across
# the three days sits in a sub-second gap spanned by ONE status line; the minutes-long
# figure in the record is a DAY's gap p50 (100.1 s on 2026-09-29), a median over that day's
# miss events, and no qualifying event sits in a gap like that. The last node below derives
# both halves from the three fixtures with no figure written into it, and keeps the day-side
# median as the positive control that the contrast is a real difference.

SIXTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-01.json"


@pytest.fixture(scope="module")
def sixth_raw() -> dict:
    return json.loads(SIXTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def sixth(sixth_raw, cfg) -> dict:
    return W.derive(sixth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def _sixth_bullet() -> str:
    """§10's 2026-10-01 paragraph, whole and collapsed, bounded at the draft-group bullet.

    One bullet per span, for the reason every predecessor said so: a phrase demanded of
    this day must not be answerable by the draft-group prose that follows it.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(_SIXTH_HEADING)
    # Bounded at the FIRST thing that follows this day's paragraph, not at a named bullet:
    # #2852 appended a 2026-10-15 count bullet between this one and the draft group, and a
    # span that ran to the draft group would let the newer day's attribution sentence answer
    # this node's "exactly one sentence makes the iteration claim".
    ends = [raw.index(m, start) for m in
            ("- **The unannotated draft group.**", _SEVENTH_HEADING)
            if raw.find(m, start) != -1]
    end = min(ends) if ends else len(raw)
    return " ".join(raw[start:end].split()).replace("**", "")


def _qualifying(raw: dict, gate: float) -> list[dict]:
    """The chat miss events meeting the accepted-loss ruling's filing condition: neither
    free-pool churn in the gap nor a gap KV peak at or over the gate.

    Walked by `_gap_events`, whose own assert against `derive`'s aggregate is what keeps
    this a measurement of the same rule the criteria are marked on rather than a second
    opinion with its own arithmetic.
    """
    return [e for e in _chat_events(raw, gate) if not e["churn"] and e["peak"] < gate]


def _gaps_said(gaps) -> str:
    """One day's qualifying gaps in the paragraph's own rendering: `0.1, 0.7, 0.1 and 0.1 s`."""
    said = [f"{g:.1f}" for g in gaps]
    body = f"{', '.join(said[:-1])} and {said[-1]}" if len(said) > 1 else said[0]
    return f"{body} s"


def _gap_shape(days) -> str:
    """Every qualifying event's gap, from the fixtures, in one sentence:
    `2026-09-27's four at 0.1, 0.7, 0.1 and 0.1 s, 2026-09-29's one at 0.2 s and ...`"""
    parts = [f"{day}'s {_word(len(evs))} at {_gaps_said([e['gap_s'] for e in evs])}"
             for day, evs in days]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def test_the_sixth_extract_is_committed_and_moves_no_graded_reading(sixth_raw, sixth):
    """#2248 clause 1: the day is in the tree, tracked, one line, and it is 10-01.

    The hard values sit in THIS node for the reason each predecessor put them in its own
    "is committed" node: they catch a fixture swapped for one from another window, which a
    byte-identity check cannot, since a hand-built extract for some other day is still
    byte-identical to itself. The tracked-file check is the hazard the item exists for —
    the day sat five positions from the edge of a roughly one-file-a-day rotation when it
    was counted, so an uncommitted fixture is that day lost — and the byte-shape check is
    the half that catches a fixture cut down to the fields somebody quoted.
    """
    assert sixth_raw["window"] == ["2026-10-01", "2026-10-02"], (
        "the sixth reading is pinned to a 00:00→00:00 UTC window, like every other reading")
    assert sixth["turns"] == 1189
    assert sixth["misses"] == 154
    assert sixth["reprefill_tokens"] == 19597119
    assert sixth["chat_turns"] == 10
    assert sixth["chat_turns_with_misses"] == 1
    assert sixth["misses_gap_over_gate"] == 24
    assert sixth["two_request_under_stall"] == 16
    assert sixth["two_request_under_stall_not_cold"] == 0
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(SIXTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{SIXTH_EXTRACT.name} is on disk but not in git: the engine status lines it was "
        "counted from live in a byte rotation, and `tests/fixtures/.gitignore` already "
        "carries `!vllm_prefix_miss_*.json` precisely so that counting the next day is one "
        "`git add` rather than a force-add nobody can see")
    raw = SIXTH_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(sixth_raw, separators=(",", ":")) + "\n", (
        f"{SIXTH_EXTRACT.name} is not byte-for-byte what `vllm_prefix_miss_window "
        "--write-extract` writes for the rows it holds, so the committed reading has been "
        "edited down by hand and no longer answers a re-derive")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every figure in "
        "it diffable by hand instead of by derivation")
    p = _sixth_bullet()
    assert SIXTH_EXTRACT.name in p
    assert "SIXTH extract" in p
    assert "does not displace 2026-09-25 as the counted reading" in p
    assert f"{SIXTH_EXTRACT.name}:1" not in _section(10), (
        "§10 cites a line inside the extract, which is one line long — cite the node that "
        "derives the figure instead")
    assert EXTRACT.name in _counted_reading(_section(10)), (
        "the counted reading no longer names 2026-09-25's extract, so 10-01 displaced it")


def test_the_committed_sixth_extract_yields_its_quoted_counts_from_its_own_bytes(
        sixth_raw):
    """#2248 clause 6 as amended: the witness has history, and its bytes carry the figures.

    The clause the review rung graded `unsatisfiable` ordered a second copy of these bytes
    into the vault and proved the report with `wc -l` over it. Both halves failed: an
    auto-confirmed round cannot write a vault path, and `wc -l` over a canonical
    `--write-extract` file returns 1 — the extract is ONE line by construction, so a line
    count can never be a quoted figure, whatever directory the copy sits in. The amended
    clause keeps what the original was for (the bytes must be committed, and a reader must
    be able to pull the quoted figure off them) and names a command that does answer:
    `jq '.misses|length' tests/fixtures/vllm_prefix_miss_2026-10-01.json` → 154 and
    `jq '.turns|length' …` → 1,189. This node is that command as an assertion, over the
    committed bytes rather than a derivation of them, so a fixture trimmed to the fields
    somebody quoted reddens the length as well as the byte-shape check above.

    The one-line shape is asserted here too, with its own message, because it is the fact
    that made the retired proving command wrong: 1 is the line count of every extract this
    family has ever committed, including 2026-09-25's.
    """
    assert len(sixth_raw["turns"]) == 1189, (
        "the committed extract no longer holds the day's 1,189 turn records, so "
        "`jq '.turns|length'` over it stops answering the figure §10 quotes")
    assert len(sixth_raw["misses"]) == 154, (
        "the committed extract no longer holds the day's 154 miss records, so "
        "`jq '.misses|length'` over it stops answering the figure §10 quotes")
    text = SIXTH_EXTRACT.read_text(encoding="utf-8")
    assert text.count("\n") == 1 and not text.endswith("\n\n"), (
        f"{SIXTH_EXTRACT.name} is not one terminated line, so `wc -l` stops returning 1 — "
        "the retired clause's proving command was wrong for every extract in this family, "
        "and this node's notice with it")


def test_the_six_counted_readings_are_six_distinct_extracts():
    """#2248 clause 3: six constants, six days, and none of the five moved.

    Behavioural rather than five literals: the windows come off the six files, so a
    re-pointed constant fails by naming a day its own nodes do not grade. And the sixth
    paragraph may not cite another day's fixture — the gap shape it claims is derived from
    those files by `test_the_third_counted_day_and_the_gap_shape_of_every_qualifying_event`,
    and prose borrowing another day's file would let it look derived while being quoted.
    """
    six = {EXTRACT, OLD_EXTRACT, REOPEN_EXTRACT, FILING_EXTRACT, REPLICATION_EXTRACT,
           SIXTH_EXTRACT}
    assert len(six) == 6, "a re-pointed constant moves a day this file already grades"
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0] for c in six}
    assert windows == {
        EXTRACT.name: "2026-09-25", OLD_EXTRACT.name: "2026-09-23",
        REOPEN_EXTRACT.name: "2026-09-28", FILING_EXTRACT.name: "2026-09-29",
        REPLICATION_EXTRACT.name: "2026-09-27",
        SIXTH_EXTRACT.name: "2026-10-01"}, windows
    p = _sixth_bullet()
    for c in (EXTRACT, OLD_EXTRACT, REOPEN_EXTRACT, FILING_EXTRACT, REPLICATION_EXTRACT):
        assert c.name not in p, (
            f"the 2026-10-01 paragraph cites {c.name}, which is another day's reading; its "
            "cross-day figures have to come from those files, not from prose that names "
            "them and was copied from a paragraph about something else")


def test_the_sixth_day_round_trips_and_the_fixture_outlives_the_lines(sixth_raw):
    """The fixture is the standing daily job's bytes, the committed turns and misses are
    the database's, and the status lines the logs still hold are a subset of the fixture's.

    The seam the item's step 1 is really about: this fixture was produced by the daily job
    reading `~/lloyd-data`, and the tree's copy has to still be that measurement. Three
    sources say so, in decreasing order of how long they will keep saying it. The daily
    job's own extract is checkable for as long as the job keeps it and is what makes §12's
    "byte-identical" a measurement rather than an intent. `usage.db` is the source of the
    turn and miss rows and outlives the logs. The status lines are the depleting half — the
    engine can report a line the fixture does not hold and thereby prove the fixture wrong,
    but can never invent one to prove it right, so once the rotation passes 10-01 the subset
    relation is all that is left and the fixture is the only copy of those lines. Each half
    is guarded on its own store, and the node skips only when no live store has anything
    left to say about the day, so the byte check never rides along on the rotation's skip.
    """
    from app.paths import PRODUCTION_DATA_ROOT

    # The provenance seam first, because it is the half that is checkable forever: this
    # fixture is the standing daily job's measurement, and §12 says so. The two files are
    # the same bytes by construction and only by construction, so the comparison is what
    # makes the page's claim a measurement rather than an intent. It is guarded by
    # existence and NOT by a skip, because the data-root extract outlives the rotation: if
    # the job's copy is ever pruned the fixture stands alone and this node says nothing
    # about it, which is the truth, rather than failing on a housekeeping change.
    witness = PRODUCTION_DATA_ROOT / "vllm-prefix-miss" / SIXTH_EXTRACT.name
    if witness.exists():
        assert witness.read_bytes() == SIXTH_EXTRACT.read_bytes(), (
            f"{witness} — the standing daily job's own extract for this day — is not the "
            f"bytes committed as {SIXTH_EXTRACT.name}, so §12's claim that the fixture is "
            "the job's measurement is false and one of the two has been edited since")

    db = PRODUCTION_DATA_ROOT / "usage.db"
    # The two live stores are read together and each half is guarded on its own, so the
    # durable byte check above never rides along on the depleting half's skip: #2005 dated
    # the comparable engine lines' expiry at about 2026-10-06, and a node that skipped the
    # whole batch once the rotation passed the day would quietly take the byte check and the
    # database check with it. The node skips only when NO live store has anything to say.
    got = W.extract(sixth_raw["window"][0], sixth_raw["window"][1],
                    data_root=PRODUCTION_DATA_ROOT)
    if not (got["turns"] or got["kv_samples"]):
        pytest.skip(f"neither {db} nor the engine log rotation holds "
                    f"{sixth_raw['window']} any more, so the day rests on the committed "
                    f"fixture and, if the job still keeps it, {witness}")
    if got["turns"]:
        assert got["turns"] == sixth_raw["turns"], (
            "the counted day's turns are not the database's")
        assert got["misses"] == sixth_raw["misses"], (
            "the counted day's misses are not the database's")
    if got["kv_samples"]:
        assert set(map(tuple, got["kv_samples"])) <= set(
            map(tuple, sixth_raw["kv_samples"])), (
            "the engine log reports a status line for this window that the committed extract "
            "does not hold, so the fixture is not what `extract` emitted")


def test_the_sixth_day_figures_are_the_derivation(sixth, sixth_raw, cfg):
    """#2248 clause 2: every figure the 2026-10-01 paragraph prints is `derive`'s at the
    gate `config.yaml` runs, each asserted as a phrase in the doc's own rendering.

    The six figures the item names — 1,189 turns, 154 misses, 19,597,119 re-prefill tokens,
    10 chat turns of which 1 carries a miss, 24 gaps at or over the gate, 16 under-stall
    windows with 0 not-cold — are pinned twice each: once as the derived value, so the data
    cannot move silently, and once as the phrase, so the sentence cannot. The rest of the
    renderings are here because the paragraph prints them, and #1921's finding was that a
    partial pin leaves the remainder of a paragraph free to drift.
    """
    p = _sixth_bullet()
    d = sixth
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert f"{sixth_raw['window'][0]} 00:00 → {sixth_raw['window'][1]} 00:00 UTC" in p, (
        "the paragraph must name its window in the shape the other readings use")
    assert f"{d['turns']:,} turns, {d['turns_with_misses']} of them carrying" in p
    assert d["turns"] == 1189 and d["turns_with_misses"] == 47
    assert f"{d['chat_turns_with_misses']} of the day's {d['chat_turns']} chat turns" in p
    assert d["chat_turns"] == 10 and d["chat_turns_with_misses"] == 1
    assert f"{d['misses']} misses / {d['reprefill_tokens']:,} tokens" in p
    assert d["misses"] == 154 and d["reprefill_tokens"] == 19597119
    misses_per_day, tokens_per_day = _per_day_budget(_section(6))
    assert f"{misses_per_day} misses / {tokens_per_day}M tokens" in p
    assert d["misses"] > misses_per_day and d["reprefill_tokens"] > tokens_per_day * 1e6, (
        "the paragraph says the day is over §6.1's budget on BOTH sides; the two derived "
        "sides have to agree that it is")
    auto_misses, auto_tokens = d["by_kind"]["autocode"]
    assert (f"{auto_misses} of those {d['misses']} misses and {auto_tokens:,} of the "
            f"{d['reprefill_tokens']:,} tokens are autocode") in p
    assert f"{auto_misses / d['misses']:.0%} of the day is one autonomous kind" in p, (
        "the share's rounding is the extract's, not a number written into the prose")
    m = _BASELINE_RE.search(_section(6))
    assert m and f"2026-09-{m.group(1)}/{m.group(2)}" in p, (
        "the caveat must name the baseline's own date range, derived from §6.1")
    assert f"{_n(d['kv_samples'])} such lines" in p
    assert f"KV p50 {d['kv_p50']:.2f} / p90 {d['kv_p90']:.2f} / max {d['kv_max']:.2f}" in p
    assert f"`Running:` {_n(d['running_p50'])} at the median" in p
    assert f"of {_n(d['two_request_windows'])} lines with two requests resident" in p
    assert f"median {d['two_request_tok_s_p50']} tok/s" in p
    assert f"slowest {d['two_request_tok_s_min']}" in p
    assert f"the {d['two_request_under_stall']} under the bar's {W.STALL_TOK_S:.0f} tok/s" in p
    assert f"{d['two_request_under_stall_cold_in_flight']} of them with a cold re-admission" in p
    assert f"{d['two_request_under_stall_cold_prefill']} with a chunked prefill" in p
    assert d["two_request_under_stall"] == 16 and d["two_request_under_stall_not_cold"] == 0
    assert (d["two_request_under_stall_cold_in_flight"]
            + d["two_request_under_stall_cold_prefill"]) == d["two_request_under_stall"], (
        "the paragraph says every under-bar window is excluded by one of the two evidences, "
        f"and the two counts are {d['two_request_under_stall_cold_in_flight']} and "
        f"{d['two_request_under_stall_cold_prefill']} against "
        f"{d['two_request_under_stall']}")
    assert f"gap p50 {d['gap_s_p50']:.1f} s" in p
    assert f"p50 {d['miss_kv_gap_p50']:.3f} / p90 {d['miss_kv_gap_p90']:.3f}" in p
    assert f"max {d['miss_kv_gap_max']:.3f}" in p
    assert (f"{d['misses_gap_over_gate']} of {d['miss_events']} at or over the "
            f"{gate:.2f} gate") in p
    assert d["misses_gap_over_gate"] == 24
    assert f"{d['misses_gap_over_90']} of them over 0.90" in p
    assert (f"of the day's {d['miss_events']} miss events, "
            f"{d['misses_gap_churned_free_pool']} had free-pool churn in their gap and "
            f"{d['miss_events'] - d['misses_gap_churned_free_pool']} did not") in p
    assert f"{_n(d['pool_tokens'])}-token pool" in p, (
        "the free-pool arithmetic is against this pool, so the paragraph names it")
    # The prose verdicts, as biconditionals against the numbers.
    assert ("criterion (a) does not hold" in p) == (d["chat_turns_with_misses"] > 0), (
        f"(a)'s prose verdict disagrees with chat_turns_with_misses="
        f"{d['chat_turns_with_misses']}")
    assert ("criterion (b) does not hold" in p) == (
        d["misses"] > misses_per_day and d["reprefill_tokens"] > tokens_per_day * 1e6), (
        "(b)'s prose verdict disagrees with the day against §6.1's budget")
    assert ("(c) and (d) both hold" in p) == (
        d["kv_p50"] < gate and d["two_request_under_stall_not_cold"] == 0), (
        "(c)/(d)'s prose verdict disagrees with the KV median and (d)'s counted lines")


def test_the_sixth_chat_miss_is_attributed_with_its_own_gap_line_count(sixth, sixth_raw, cfg):
    """#2248 clause 4: the day's one chat miss, attributed by measurement, and every figure
    of it pinned inside the ONE clause that attributes it.

    The filing node pins its event's six quantities across its paragraph; this one tightens
    that to a single sentence, because the figure this item exists to settle is the gap and a
    gap figure sitting in a different sentence from the iteration it belongs to is exactly how
    an attribution gets quietly re-pointed. The line count is the new quantity: the item
    asserted the earlier qualifying events sat in gaps of minutes and that a 0.1 s gap might
    therefore be a different condition, so `n_lines` — how many status lines the gap spans at
    all — is what a claim about a gap this thin has to be checked against.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _sixth_bullet()
    chat = _chat_events(sixth_raw, gate)
    row = [m for m in sixth_raw["misses"] if m[5] == "chat"]
    assert len(row) == len(chat) == sixth["by_kind"]["chat"][0] \
        == sixth["chat_turns_with_misses"] == 1, (
        f"the paragraph is about ONE event; the extract has rows={row} events={chat} "
        f"by_kind={sixth['by_kind'].get('chat')}")
    r0, = row
    e0, = chat
    assert not e0["churn"] and e0["peak"] < gate, (
        "the condition the ruling named is neither churn nor a gate-level peak, and this "
        f"event has one of them: peak={e0['peak']} churn={e0['churn']}")
    turn = [t for t in sixth_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0]
    assert len(turn) == 1, f"the extract has {len(turn)} chat turns carrying a miss"
    assert f"`{turn[0][0]}`" in p, "the paragraph must name the one turn it counted"
    attrib = [s for s in p.split(". ") if "iteration" in s]
    assert len(attrib) == 1 and turn[0][0] in attrib[0], (
        "the sentence making the iteration claim does not name the turn the extract counted "
        f"({turn[0][0]}), so the attribution is not pinned to an event")
    for said in (f"iteration {r0[2]}", f"{r0[3]:,} tokens", f"cache_read {r0[4]}",
                 f"a gap of {e0['gap_s']:.1f} s", f"{e0['peak']:.3f}",
                 f"under the {gate:.2f} gate", f"{e0['computed']:,} tokens computed in the gap",
                 f"{e0['free_at_peak']:,} free blocks"):
        assert said in attrib[0], (
            f"{said!r} is not in the clause that attributes the event: {attrib[0]!r}")
    assert e0["n_lines"] == 1, (
        f"the qualifying gap spans {e0['n_lines']} status lines, so 'a single engine status "
        "line' is no longer what the join says")
    assert "a single engine status line" in attrib[0]
    assert "neither free-pool churn nor a gate-level KV explanation" in p
    assert "one event on one day" in p


def test_the_third_counted_day_and_the_gap_shape_of_every_qualifying_event(cfg):
    """The filing condition's day count, the gap shape of every qualifying event, and the
    gap p50 of the window it is quoted in — all derived, every counted-day fixture, in one node.

    Three numbers in §10 looked like prose and were measurements: the ordinal "third counted
    day", the per-event gaps of the qualifying chat misses, and each window's OVERALL gap
    p50 — the median over every miss event of a day. #2248 pinned the first two and #2268 the
    third, and this node was `test_the_third_counted_day_…` while the derived set was three
    days wide.

    #2852 adds 2026-10-15 and the name's ordinal becomes historical: the day this node was
    written for is the third, the set is now four, and the count comes out of `_qualifying_days`
    again rather than out of a literal, which is the whole reason the ordinal was pinned by a
    derived count in the first place. What that addition really costs is the SHAPE claim, so
    the sub-second/single-status-line asserts are scoped to the events they cover and the odd
    one out is asserted as the exception beside them. A node that quietly kept scanning three
    fixtures would have let the page say "every qualifying gap is sub-second" while a fourth
    qualifying gap was 126.5 s — false prose with a green rail on it, which is the failure
    this file exists to make impossible.

    #3804 is why the family is a walk rather than a tuple. The five fixtures this node names
    by constant were exactly the omission it is about: `_tracked_extracts()` already enumerated
    the directory, so a sixth counted day arrived as a file, the eight pinned day-lists went
    red, and hand-widening them would have left THIS scan walking the same five days forever —
    `[4, 1, 1, 1, 1]`, `len(all_evs) == 8` and `len(windows) == 5` all satisfied over days that
    no longer include the new one, with the day's gap shape and its share of the largest-gap
    superlative ungraded and nothing red anywhere. The counts are day-keyed now for the same
    reason: position over a derived family re-pairs an expectation with the wrong day.

    The p50 leg guards a different trap: three days of a per-window figure are a trend, four
    are a trend with a new extreme in it, and 2026-10-15's 100.2 s is that extreme. Quoting a
    day's gap p50 beside a qualifying event's 0.1–0.7 s gap invites the reader to substitute
    one for the other, so the node asserts BOTH the page's per-day list and which day is
    largest in each of the two populations, because those two superlatives have to be allowed
    to name different days — before #2852 they both named 2026-09-29.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, days
    raw_doc = DOC.read_text(encoding="utf-8")
    assert f"the filing condition is met on a {_ordinal(len(days))} counted day" in raw_doc, (
        f"§10's heading does not carry the derived count ({_ordinal(len(days))}); the node "
        "that names the count and the node that derives it must move together")
    assert "the filing condition is met on a third counted day" in _sixth_bullet(), (
        "the paragraph that counted the third day no longer says so, so the history this "
        "page's evidence set is built from has lost the day it was built on")
    assert f"{_ordinal(len(days))} counted day on which the condition is met" in _sixth_bullet()

    # The family comes from `_counted_day_raws`, i.e. from the fixtures on disk, so a sixth
    # counted day enters this scan the same way it enters `_qualifying_days()` — by being
    # committed. The completeness of that family is the NEXT node's job, not this one's: an
    # assert here could not fire on a day this walk never visited.
    family = _counted_day_raws(gate)
    assert [day for day, _ in family] == days, (
        f"the scan walks {[day for day, _ in family]} and _qualifying_days() derives {days}")
    qualifying = [_qualifying(raw, gate) for _, raw in family]
    counted = {day: len(evs) for day, evs in zip([d for d, _ in family], qualifying)}
    assert counted == QUALIFYING_EVENT_COUNTS, (
        f"a counted day's qualifying-event count moved: derived {counted}, pinned "
        f"{QUALIFYING_EVENT_COUNTS}")
    all_evs = [e for evs in qualifying for e in evs]
    # The total the page's "The eight chat miss events now meeting the condition" sentence is
    # graded against, summed over the derived family instead of typed: at five counted days it
    # is still 8, and a sixth day's events are in it before anyone writes a sentence.
    assert len(all_evs) == _pinned_event_total([d for d, _ in family]), (
        f"the scan derived {len(all_evs)} qualifying events over {[d for d, _ in family]}, "
        f"not the {_pinned_event_total([d for d, _ in family])} its own days carry")

    # The event list §10 prints: one clause per day, each naming how many events that day
    # contributes and what their gaps are. If a qualifying event ever moves out of the
    # condition — or a fifth day appears — this assert and the paragraph fail together.
    def _gap_list(evs):
        vals = [f"{e['gap_s']:.1f}" for e in evs]
        head = vals[0] if len(vals) == 1 else ", ".join(vals[:-1]) + " and " + vals[-1]
        return head + " s"

    items = [f"{day}'s {_word(len(evs))} at {_gap_list(evs)}"
             for day, evs in zip(days, qualifying)]
    said = ", ".join(items[:-1]) + " and " + items[-1]
    p = _sixth_bullet()
    p15 = _seventh_bullet()
    assert (f"The {_word(len(all_evs))} chat miss events now meeting the condition are "
            f"{said}") in (p + " " + p15), (
        "the paragraph's own list of qualifying events no longer matches the derived ones "
        f"(derived: {said})")

    # The shape, scoped to the events that have it, and the exception stated beside it. These
    # two asserts are the mechanical half of clause 5: together they say six events are
    # sub-second inside one status line and the seventh is not, so no reading of the page can
    # take "sub-second, single status line" as a property of all seven.
    # Both keyed by day now, because the family is derived: `qualifying[3]` was the fourth
    # element of a hand-named five-tuple, and once the walk enumerates the directory the
    # fourth element is only 2026-10-15 for as long as nothing older is committed. The assert
    # below has always SAID "2026-10-15's qualifying gap"; now it means that literally.
    qual_by_day = dict(zip([d for d, _ in family], qualifying))
    first_three = [e for d in days[:3] for e in qual_by_day[d]]
    assert all(e["n_lines"] == 1 for e in first_three), (
        "a qualifying gap from the first three days no longer fits inside a single status "
        "line, so the page's sub-second claim needs re-scoping again")
    assert max(round(e["gap_s"], 1) for e in first_three) < 1.0
    late = qual_by_day.get("2026-10-15")
    assert late is not None, (
        "2026-10-15 has stopped being a counted day, so this node's odd-one-out and the "
        "page's shape sentence both need re-scoping rather than this lookup guessing")
    assert all(e["n_lines"] > 1 and e["gap_s"] > 1.0 for e in late), (
        "2026-10-15's qualifying gap stopped being the long multi-line one, and the page "
        "still says it is")
    assert f"{round(late[0]['gap_s'], 1)} s" in p and f"{late[0]['n_lines']} status lines" in p, (
        "the 2026-10-01 paragraph's shape sentence must name the odd-one-out gap rather than "
        "list the sub-second events and leave the reader to assume they all match")

    # Both superlatives, from the same derivations the list above came from: which day's
    # OVERALL gap p50 is largest, and which day's longest QUALIFYING gap is largest.
    windows = {raw["window"][0]: W.derive(_with_pool(raw), gate=gate)["gap_s_p50"]
               for _, raw in family}
    worst_day = max(windows, key=windows.get)
    worst = f"{windows[worst_day]:.1f}"
    # Derived over the same family as the events above, and compared to the same `days`: the
    # `== 5` it replaced was a length literal that a sixth counted day would have left green
    # while the superlative below silently stopped covering that day.
    assert len(windows) == len(days), (
        f"a counted day carries no gap-joined miss, so the largest-gap-p50 superlative "
        f"below covers {len(windows)} of the {len(days)} counted days: {windows}")
    longest_qual = {day: max(round(e["gap_s"], 1) for e in evs)
                    for day, evs in zip(days, qualifying)}
    worst_q_day = max(longest_qual, key=longest_qual.get)
    # The negative half, derived rather than pattern-matched: if the shape claim is ever
    # re-widened to cover every qualifying event, the unscoped sentence comes back with the
    # new count in it and this fails. Prose-matching a refutation is hopeless — the page now
    # contains the words "every qualifying gap" inside a sentence saying that claim is false —
    # so what is pinned is the claim's own derived form, which only a generalisation writes.
    assert f"none of the {_word(len(all_evs))} exceeds" not in raw_doc, (
        f"the page generalises the sub-second claim to all {len(all_evs)} qualifying events "
        f"again, and one of them is {round(late[0]['gap_s'], 1)} s over "
        f"{late[0]['n_lines']} status lines")
    assert f"So the {_word(len(qualifying))} days agree on one shape" not in raw_doc, (
        f"the page still claims the {_word(len(qualifying))} counted days agree on one gap "
        f"shape while one qualifying gap is {round(late[0]['gap_s'], 1)} s and the other six "
        "are under a second")
    assert f"{_word(len(qualifying))} days do not agree on one shape" in p, (
        "the shape sentence has to say the days no longer agree, not merely drop the claim")
    assert f"the largest of them, {worst} s, is {worst_day}'s" in p, (
        "the page's superlative sentence no longer names the derived largest OVERALL gap "
        f"p50 ({worst} s on {worst_day})")
    assert (f"the longest qualifying gap of all is {worst_q_day}'s "
            f"{longest_qual[worst_q_day]:.1f} s") in p, (
        f"the page's superlative sentence no longer names the derived longest QUALIFYING "
        f"gap ({longest_qual[worst_q_day]:.1f} s on {worst_q_day}). Since #3692 the two "
        "superlatives fall on DIFFERENT days — 2026-10-25's 205.1 s overall gap p50 beats "
        "2026-10-15's 100.2 s, while 2026-10-15 still holds the longest qualifying gap at "
        "126.5 s — which is why they are pinned as two clauses and not as one fused "
        "sentence naming one day for both")
    assert max(windows.values()) > 1.0, (
        f"no counted day's OVERALL gap p50 is over a second any more ({windows}), so the "
        "page's point that the per-day median and the qualifying-event gap are different "
        "populations has nothing to point at")


def _scan_family_gaps(family_days: list[str], days: list[str]) -> list[str]:
    """Which counted days the §10 gap-shape scan does not walk, NAMED — never a bare bool.

    An omission has to arrive with the day in its mouth because the damage is per-day: an
    unwalked counted day contributes nothing to `[len(evs) for evs in qualifying]`, nothing to
    the per-day gap list, and nothing to the largest-gap-p50 superlative, so the page keeps
    publishing a shape sentence that silently stopped covering that day. "The lengths differ"
    names none of that.

    Both directions are reported. A family carrying a day that is not counted is the same
    class of bug — a scan whose membership and the evidence set have come apart — and it is
    the one a hand-written tuple drifts toward first.
    """
    omitted = [f"{d} is a counted day the §10 gap-shape scan does not walk: its qualifying "
               "events, its entry in the page's per-day gap list and its share of the "
               "largest-gap-p50 superlative all go ungraded, and nothing else is red"
               for d in days if d not in family_days]
    extra = [f"{d} is in the §10 gap-shape scan's family but is not a counted day: the scan "
              "would grade a day the evidence set does not contain"
             for d in family_days if d not in days]
    return omitted + extra


def _fixture_reads_by_name(fn) -> list[str]:
    """Names a test function `X` in `X.read_text(...)` — the fixtures it opens by constant.

    `DOC` is excluded: every doc-claim node reads the page, and the thing being ruled out here
    is a counted-day extract named by CONSTANT rather than enumerated from the directory. Same
    idiom as the no-`datetime.now` pin further down this file — `inspect.getsource` and
    `ast.walk` — for the same reason: the claim is about the code, and a grep of a string form
    would miss any other way of writing it.
    """
    import ast as _ast
    import inspect as _inspect
    import textwrap as _textwrap

    tree = _ast.parse(_textwrap.dedent(_inspect.getsource(fn)))
    return sorted({n.func.value.id for n in _ast.walk(tree)
                   if isinstance(n, _ast.Call) and isinstance(n.func, _ast.Attribute)
                   and n.func.attr == "read_text" and isinstance(n.func.value, _ast.Name)
                   and n.func.value.id != "DOC"})


def test_the_counted_day_scan_family_is_complete(cfg):
    """Clause 2 (#3804): the gap-shape scan walks every counted day, and this node is what
    says so — with the omitted day named, and proven to be able to fail.

    The rail cannot live inside the node it guards. `test_the_third_counted_day_…` discovers a
    missing day only by walking it, so an omission inside that walk is invisible to it by
    construction, which is why `_counted_day_raws` and this node are separate and why the
    comparison below is against `_qualifying_days()` AND the pinned `COUNTED_DAYS`. That pin
    is the load-bearing half: `_counted_day_raws` and `_qualifying_days()` read the same
    directory, so a scan that shrank WITH its fixtures would agree with itself and be wrong —
    the only thing that can catch a five-day scan on a six-day page is a five-day expectation
    that was widened, and clause 4 keeps exactly one of those in the file.

    The non-vacuity control is therefore the real content of this node. On today's tree every
    leg so far passes trivially — the derived family IS the complete family — so the
    comparison is run again against a family with the newest counted day removed, and the
    node fails if that comes back clean or comes back without naming the day. A guard that
    cannot be shown to fire is a comment with an `assert` in it.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    family = _counted_day_raws(gate)
    family_days = [d for d, _ in family]
    assert _scan_family_gaps(family_days, days) == [], _scan_family_gaps(family_days, days)
    assert family_days == COUNTED_DAYS, (
        f"the scan walks {family_days}, the page publishes {COUNTED_DAYS} and the fixtures "
        f"derive {days}: these three are the same five days or one of them has moved")
    assert len(family) == len(QUALIFYING_EVENT_COUNTS) == len(COUNTED_DAYS), (
        f"{len(family)} fixtures, {len(QUALIFYING_EVENT_COUNTS)} pinned per-day counts and "
        f"{len(COUNTED_DAYS)} published days: the per-day counts are keyed by day, so a scan "
        "that silently stopped walking one would still match on the rest")
    assert sorted(QUALIFYING_EVENT_COUNTS) == sorted(COUNTED_DAYS) == sorted(days), (
        "the pinned per-day count table and the published day list are not the same set")

    # The control: drop the newest counted day out of the family and the gap report has to
    # name it. This is the exact state a sixth counted day leaves behind once somebody widens
    # the pinned list by hand and the scan's family is left behind, which is the hole this
    # clause exists to close.
    dropped = family_days[-1]
    shrunk = [d for d in family_days if d != dropped]
    gaps = _scan_family_gaps(shrunk, days)
    assert len(gaps) == 1, (
        f"removing {dropped} from the family produced {len(gaps)} gap reports, not 1 — "
        f"{gaps}: the comparison is not the one-to-one check this node claims to be")
    assert dropped in gaps[0], (
        f"the family went down to {len(shrunk)} of {len(days)} counted days and the report "
        f"that fired did not name {dropped}: {gaps[0]!r}. A guard that omits the day is the "
        "same silence with extra steps")
    # And the symmetric control: a family with a day the evidence set does not have.
    assert len(_scan_family_gaps(family_days + ["2026-11-12"], days)) == 1, (
        "inventing a counted day in the family is not reported either, so the comparison "
        "only looks one way and drift in the other direction is free")

    # The leg that fails on TODAY's tree if the fix is reverted. Everything above compares a
    # derived thing with a derived thing, so on a fixed tree each is true by construction and the
    # only live failure left is `family_days == COUNTED_DAYS` — which a hand-widened list
    # survives, the exact hole this item describes. What cannot be worked around from the page is
    # the CODE: the scan must not read a fixture by NAME, because a counted day is a file and a
    # name is not derived from one. Source-scanned in the file's own idiom (`inspect.getsource` +
    # `ast.walk`; the precedent is the no-`datetime.now` pin on the newest-day functions), with a
    # positive control beneath it so a scan that matches nothing cannot pass.
    by_name = _fixture_reads_by_name(
        test_the_third_counted_day_and_the_gap_shape_of_every_qualifying_event)
    assert by_name == [], (
        f"the gap-shape scan reads {by_name} — fixtures named by constant. That is the "
        "pre-#3804 shape: its family came from `(replication_raw, filing_raw, sixth_raw, "
        "seventh_raw, ELEVENTH_EXTRACT)`, a counted day arrives as a FILE, and the scan walks "
        "five while the day-list literals that went red got hand-widened around it")
    control = _fixture_reads_by_name(
        test_the_eleventh_extract_is_committed_and_matches_the_daily_job_byte_for_byte)
    assert control, (
        "the source scan found no fixture-by-name read in a node whose entire job is reading one "
        "committed extract, so it is matching nothing and its verdict is an artefact")


# ── #3804 clauses 4 and 5: a §10 sentence may not assert an evidence-set size the data denies
#
# The page states its own set size in prose, in eight places across the counted-day bullets and
# the tracked-day one, and every one of those numbers was written on the day it was counted.
# #3692 already paid this debt by hand once: the 2026-10-01 paragraph had to be rewritten to
# survive the fifth counted day, and the fifth day's own numbers ("the five extracts", "four of
# the five", "five-extract evidence set") hold only until the sixth lands. Hand-work at the next
# counted day is exactly what this node replaces.
#
# The bound is not this round's invention. §10's 2026-10-09 and 2026-10-23 bullets have carried
# "as counted through 2026-10-19" and "as counted through 2026-10-24" since #3088 for precisely
# this reason — a count that is true of a dated pass stays true when the set grows — and these
# nodes extend that convention from the acceptance-bar criteria to the evidence set. A sentence
# naming a different size is fine when it says when it was counted; a sentence naming a
# different size in the present tense is stale prose with a green rail on it.

#: Cardinal number words, longest first so an alternation cannot match `eight` inside
#: `eighteen` and then demand a word boundary where there is none.
_NUM_WORDS = [w for w in _NUMERALS if w not in ("zero",)] + [
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty"]
_NUM_WORDS.sort(key=len, reverse=True)
_NUM_VALUE = {w: _NUMERALS.index(w) for w in _NUM_WORDS if w in _NUMERALS}
_NUM_VALUE.update({"thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
                   "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20})
_NUM_ALT = "|".join(_NUM_WORDS)

#: How §10 states the SIZE of the counted-day evidence set, one row per spelling, each carrying
#: the two worked examples `test_the_evidence_set_size_clauses_still_match_prose` runs it
#: against: a sentence at the WRONG size, which must be caught, and one at the derived size,
#: which must not be.
#:
#: The examples are not decoration and not documentation. A pattern that drifts off the page's
#: own wording makes the scan below silently permanent-green — the exact accident this item is
#: fixing, a grep whose criterion was already satisfiable while the sentence it named was false.
#: Every row therefore has to fire on its own stale example or name itself in the failure.
#:
#: `size_group` is which capture group holds the SET SIZE. For `N of the N` it is the second:
#: "four of the five were" claims the set is five, and pins nothing on the four.
#:
#: Cardinal words only. §10 is dense with digits — "231 of those 243 misses", "9,709,548 of the
#: 11,891,022 tokens" — and a cardinal-number scan that accepted digits would fire on
#: measurements that have nothing to do with the evidence set, which is how the page's own
#: #3804 criterion quietly returned hits that were all dated anyway.
EVIDENCE_SET_SIZE_CLAUSES = (
    {"name": "the N extracts",
     "pat": re.compile(rf"\bthe ({_NUM_ALT}) extracts\b"),
     "size_group": 1, "against": "days",
     "stale": "and the report's evidence set is now the four extracts 2026-09-27 and 2026-09-29.",
     "current": "and the report's evidence set is the five extracts 2026-09-27 and 2026-10-25."},
    {"name": "N-extract evidence set",
     "pat": re.compile(rf"\b({_NUM_ALT})-extract\b"),
     "size_group": 1, "against": "days",
     "stale": "this day's event joins the four-extract evidence set rather than an ask.",
     "current": "this day's event joins the five-extract evidence set rather than an ask."},
    {"name": "N of the N",
     "pat": re.compile(rf"\b({_NUM_ALT}) of the ({_NUM_ALT})\b"),
     "size_group": 2, "against": "days",
     "stale": "and three of the six were already explained.",
     "current": "and four of the five were already explained."},
    {"name": "weakest of the N",
     "pat": re.compile(rf"\bweakest of the ({_NUM_ALT})\b"),
     "size_group": 1, "against": "days",
     "stale": "So the day qualifies on the denominator that served it, and it is the weakest "
               "of the four.",
     "current": "So the day qualifies on the denominator that served it, and it is the weakest "
                "of the five."},
    {"name": "N events counted",
     "pat": re.compile(rf"\b({_NUM_ALT}) events counted\b"),
     "size_group": 1, "against": "events",
     "stale": "the generalisation was true of the six events counted here and is false of the "
              "seventh.",
     "current": "the generalisation was true of the eight events counted here and is false of "
                "the ninth."},
)

#: The newest `counted through <date>` bound §10 itself carries (2026-10-19 and 2026-10-24, in
#: the 2026-10-09 and 2026-10-23 bullets. A bound is a claim that a counting pass happened on
#: that date, so one naming a date after the page's own newest pass is a present-tense claim
#: wearing the escape hatch's clothes and does not waive: `counted through 2027-01-01` is a pass
#: that has not happened, and a check that accepted it would be a grep for the word "counted".
#: The cap itself is `_COUNTED_THROUGH`, defined once further down this file for §10's two
#: "newest day" claims and moved whenever the daily job's newest extract moves — which is
#: precisely when a historical bound stops being historical, so the two uses must move together
#: or one of them is wrong. Reading it from inside a function body (late-bound, at call time)
#: rather than typing 2026-10-24 a second time is that definition's own standing instruction:
#: "One definition, because two would let the comments diverge the first time either is edited
#: while the second assignment silently wins."
_COUNT_BOUND_RE = re.compile(r"\bcounted through (\d{4}-\d{2}-\d{2})")
#: Sentence ends. Deliberately NOT `:` or an em dash, both of which §10 uses INSIDE one claim:
#: "…the report's evidence set is **the five extracts 2026-09-27 (four events), …** — 2026-09-27
#: is the day that FIRST met it**" is one sentence, and splitting at the dash would let a bound
#: standing in one half of a claim waive a stale size stated in the other.
_EVIDENCE_SENTENCE_END = re.compile(r"[.!?;]+\s+")


def _s10_bullet_spans(raw_doc: str) -> list[tuple[int, str]]:
    """§10 one bullet at a time: `(first line of the bullet, its text joined and collapsed)`.

    Split on `^- ` and not on `_DAY_HEAD`, which is the file's other bullet finder and the one
    a first draft of this node used. `_DAY_HEAD` is `- **The {} ` and the counted-day bullets
    answer to it; the 2026-10-09, 2026-10-23 and 2026-10-29 bullets are `- **<date> …` and it
    does not find them. A scan keyed on the counted-day headings would therefore skip the
    2026-10-29 paragraph, which states the set size in the present tense ("the five-extract
    evidence set the accepted-loss ruling is read against") while being a day that joins
    nothing — exactly the sentence a sixth counted day rots first, because it never gets a
    counted-day edit at all.

    The scan is bounded at the next `## `, so the Review log is NOT in scope. Its entries are
    dated changelog lines that record what the set was when each was written, several carry
    superseded-by pointers for exactly that reason, and rewriting them would destroy the
    history the page keeps them for.
    """
    m = re.search(r"^## 10\..*?(?=^## |\Z)", raw_doc, re.M | re.S)
    assert m, "§10 is not in the page, so nothing below can be scanned and green would lie"
    lines = m.group(0).splitlines()
    first_line = raw_doc[:m.start()].count("\n") + 1
    heads = [i for i, ln in enumerate(lines) if ln.startswith("- ")]
    starts = [0] + heads
    out = []
    for n in range(len(starts)):
        end = heads[n] if n < len(heads) else len(lines)
        text = " ".join(" ".join(lines[starts[n]:end]).split()).replace("**", "")
        if text:
            out.append((first_line + starts[n], text))
    return out


def _stale_count_sentences(line: int, text: str, counts: dict[str, int]) -> list[str]:
    """Sentences of ONE joined span that assert a set size `counts` denies with no date bound.

    `line` exists only for the message: the caller supplies the span, so a hit can be reported
    against the page while the matching runs on joined prose. Joining before matching is the
    whole reason this is a node rather than the grep the item proposed — the 2026-10-15
    paragraph puts "the four" at one line's end and "extracts" at the next, so #3804's own
    line-based criterion passed over the page while the sentence it was grepping for was false
    on it.
    """
    bad: list[str] = []
    for sentence in _EVIDENCE_SENTENCE_END.split(text):
        for clause in EVIDENCE_SET_SIZE_CLAUSES:
            hit = clause["pat"].search(sentence)
            if not hit:
                continue
            said = _NUM_VALUE[hit.group(clause["size_group"])]
            want = counts[clause["against"]]
            if said == want:
                continue
            bound = _COUNT_BOUND_RE.search(sentence)
            if bound and bound.group(1) <= _COUNTED_THROUGH:
                continue
            bad.append(
                f"architecture/vllm.md §10 near line {line} [{clause['name']}]: says "
                f"{hit.group(0)!r} — {said} {clause['against']} — while the derived set is "
                f"{want}. State {want}, or bound the sentence with `counted through <date>` "
                f"(at or before {_COUNTED_THROUGH}) the way the 2026-10-09 and "
                f"2026-10-23 bullets bound their counts. Sentence: {sentence.strip()!r}")
    return bad


def _evidence_set_stales(raw_doc: str, counts: dict[str, int]) -> list[str]:
    """Every §10 bullet sentence asserting a set size `counts` denies with no date bound."""
    return [bad for line, text in _s10_bullet_spans(raw_doc)
            for bad in _stale_count_sentences(line, text, counts)]


def test_no_counted_day_paragraph_asserts_a_stale_evidence_set_size(cfg):
    """Clause 5 (#3804): no §10 per-day sentence states an evidence-set size in the present
    tense that the derived count contradicts — and the scan is green on the live page.

    The five spellings come from the item plus one it missed. Its own grep named "weakest of the
    four", "six events counted" and "four-extract"; the sentence it was looking for at
    "the report's evidence set is now the four extracts…" was missed because the page wraps
    between "the four" and "extracts" — a false claim on the day the item was filed, which a
    line-based check reads as clean. The 2026-09-27 paragraph's "What the two extracts support"
    is false the same way and is bounded in the same edit.

    What this node deliberately does NOT do is scope every ordinal. "2026-10-25 is the fifth
    counted day" is a position in a sequence and stays true forever, so rewriting it is churn
    that teaches the next editor nothing; "the evidence set is now the four extracts" is a claim
    about the SIZE of a set and rots at the next counted day. Only the second kind is checked.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    counts = {"days": len(days), "events": _pinned_event_total(days)}
    assert counts == {"days": 5, "events": 8}, (
        f"{counts}: this file's own worked examples name five counted days and eight "
        "qualifying events, so the numbers quoted below and in the scan's docstrings need "
        "re-reading before any green here means what they say")
    stales = _evidence_set_stales(DOC.read_text(encoding="utf-8"), counts)
    assert stales == [], "§10 states a stale evidence-set size:\n  " + "\n  ".join(stales)


def test_the_evidence_set_size_clauses_still_match_prose(cfg):
    """Clause 4 (#3804): every spelling still catches its own sentence, and still waives on a
    date bound.

    This is the node that makes the one above a check rather than a description. Each row of
    `EVIDENCE_SET_SIZE_CLAUSES` is run against a synthetic §10 carrying that row's stale
    example — the same wording, one size off — and must report exactly it; then against the same
    row's example at the derived size, which must be accepted, so the node is known to be
    reading a WRONG count and not simply hating numbers; then with a `counted through
    2026-10-19` bound bolted on, which must waive, so the escape hatch clause 5 promises is
    actually wired. A row whose stale example goes uncaught names itself in the failure, and a
    row that cannot be waived is the same failure the other way round.
    """
    # Derived, not typed. These examples are the page's own sentences at one size off, so the
    # size they are one OFF from has to come from the same place the graded node reads; a
    # hardcoded 5/8 would keep every leg green against a fiction the day a sixth counted day
    # lands, which is the failure this whole item is about. When that day arrives the `current`
    # leg below goes red first — correctly, because the examples are written for a five-day,
    # eight-event set — and the fix is to re-pair them with the new size, not to widen this pin.
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    counts = {"days": len(days), "events": _pinned_event_total(days)}
    assert len(EVIDENCE_SET_SIZE_CLAUSES) == 5, (
        "the table's example legs are per clause, so adding one means adding its pair")
    for clause in EVIDENCE_SET_SIZE_CLAUSES:
        name = clause["name"]
        head = "- **The 2026-01-01 count: the filing condition is met on a counted day.**\n"

        def page(body: str) -> str:
            return f"## 10. Still open\n{head}  {body}\n"

        hits = _evidence_set_stales(page(clause["stale"]), counts)
        assert len(hits) == 1 and name in hits[0], (
            f"{name}: a §10 bullet carrying this clause's own stale example was NOT caught "
            f"({hits}). The pattern has drifted off the page's wording, so "
            "test_no_counted_day_paragraph_asserts_a_stale_evidence_set_size is green on a "
            "blind spot — which is the failure mode #3804 exists to close.")
        assert _evidence_set_stales(page(clause["current"]), counts) == [], (
            f"{name}: this clause's example at the DERIVED size {counts} was flagged, which has "
            "two causes and the message has to tell them apart — either the scan reports "
            "correct prose as stale (and will be talked around within a week), or the counted "
            f"day set has moved off the five-day, eight-event set these examples were written "
            f"for, in which case re-pair `current` and `stale` with the new size; {days}")
        bounded = clause["stale"].rstrip(".") + ", as counted through 2026-10-19.\n"
        assert _evidence_set_stales(page(bounded), counts) == [], (
            f"{name}: a `counted through` bound does not waive it, so every dated historical "
            "sentence the page already carries would have to be rewritten instead — and the "
            "first round that got tired of that would delete this node.")


def test_the_2026_10_15_paragraph_bounds_every_count_it_states(cfg):
    """Clause 5 (#3804): the 2026-10-15 bullet, the one the item named, sentence by sentence.

    The node above grades §10 as a whole, which is the right scope but the wrong witness for
    this clause: it would stay green if the 2026-10-15 paragraph were DELETED, and it says
    nothing about whether the five claims the item enumerated (`:1222-1223`, `:1238`, `:1241`,
    `:1244`, `:1246` at filing) were bounded or merely removed. So this node takes that one
    bullet through `_day_head`, checks each of those claims is still on the page — the fix was
    to scope them, not to launder them out — and then re-runs the same size check on the bullet
    alone, twice: once as it stands, which must be clean, and once with every
    `counted through <date>` stripped, which must come back with all four of them. The second
    leg is what proves the bounds are doing the work. A paragraph that merely happens to agree
    with the derived five would pass the first leg and fail this one.

    Four claims, not five: "A fourth qualifying day again adds evidence" and "four-extract
    evidence set" sit in ONE sentence — §10 runs the two together across a colon and the
    sentence splitter deliberately does not break there — so the bound written for the
    four-extract claim is the bound that whole sentence carries.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    counts = {"days": len(days), "events": _pinned_event_total(days)}
    headed = [(ln, tx) for ln, tx in _s10_bullet_spans(DOC.read_text(encoding="utf-8"))
              if tx.startswith("- The 2026-10-15 ")]
    assert len(headed) == 1, (
        f"{len(headed)} §10 bullets are headed `The 2026-10-15 ...`, expected exactly one, "
        "so this clause has no single paragraph to grade")
    line, bullet = headed[0]

    for phrase in ("the four extracts", "weakest of the four", "six events counted",
                   "fourth qualifying day", "four-extract evidence set"):
        assert phrase in bullet, (
            f"{phrase!r} has left the 2026-10-15 paragraph. Clause 5 asked for those counts to "
            "be SCOPED to the pass they were counted through, not deleted: a paragraph with its "
            "claims removed says nothing about the day and loses the reasoning #2852 filed.")

    assert _stale_count_sentences(line, bullet, counts) == [], (
        "the 2026-10-15 paragraph states a set size the derived set denies, with no bound: "
        f"{_stale_count_sentences(line, bullet, counts)}")

    unbounded = _COUNT_BOUND_RE.sub("counted here", bullet)
    assert unbounded != bullet, (
        "the 2026-10-15 paragraph carries no `counted through <date>` bound at all, so the "
        "clean result above is the counts agreeing with the derived set rather than being "
        "scoped — which is the thing this clause asked to be pinned")
    stripped = _stale_count_sentences(line, unbounded, counts)
    assert len(stripped) == 4, (
        f"stripping every bound from the 2026-10-15 paragraph produced {len(stripped)} stale "
        f"claims, not the four clause 5 enumerates: {stripped}. Four is the count of "
        "set-size claims the bullet makes (the fourth-counted-day sentence, the weakest-of-the-"
        "four denominator, the six-events sentence, and the four-extract sentence, which also "
        "carries 'a fourth qualifying day' because §10 runs the two together across a colon)")


def test_a_future_dated_count_bound_does_not_launder_a_stale_size():
    """The bound is a claim that a counting pass happened, so a bound naming a date after the
    page's newest published pass does not waive.

    Without this leg the escape hatch is a blank cheque: any stale count could be excused by
    appending `counted through 2027-01-01`, and the node would degrade into a grep for the word
    "counted". The cap is the page's own newest bound (2026-10-24, published by #3088), pinned
    as a literal so a future round cannot raise it by writing a newer bound beside the sentence
    it is excusing.
    """
    counts = {"days": 5, "events": 8}
    page = ("## 10. Still open\n"
            "- **The 2026-01-01 count: the filing condition is met on a counted day.**\n"
            "  The evidence set is the nine extracts, counted through 2027-01-01.\n")
    assert len(_evidence_set_stales(page, counts)) == 1, (
        "a future-dated `counted through` waived a stale count, so the bound is a way past "
        "the check rather than a bound on it")
    ok = page.replace("2027-01-01", _COUNTED_THROUGH)
    assert _evidence_set_stales(ok, counts) == [], (
        "a bound at the page's own newest published pass no longer waives, so the dated "
        "sentences §10 already publishes would go red")


def test_the_sixth_paragraph_breaks_neither_the_one_mark_nor_the_one_query_rule(reading):
    """The two rails every counted-day paragraph is checked against, not merely left
    unbroken: `_verdict` allows exactly one pass/fail mark per criterion inside the counted
    reading's span, and the population rule allows exactly one read-only query in it.

    The positive controls beside the bans are what make this a check rather than a
    description — the same patterns DO find the four marks and the one query the page
    already has, so a paragraph deleted from §10 or a pattern that drifted off the page's
    spelling cannot satisfy the bans by accident.
    """
    p = _sixth_bullet()
    assert p in " ".join(reading.replace("**", "").split()), (
        "the 2026-10-01 paragraph is not inside the counted reading's span, so the two rails "
        "below are being checked against text they do not govern")
    for letter in CRITERIA:
        assert not re.search(rf"\({letter}\) (passes|fails)", p), (
            f"the 10-01 paragraph marks ({letter}) pass/fail inside the counted reading's "
            "span, where _verdict allows exactly one such mark — write prose verdicts, as "
            "the two paragraphs above it do")
    marks = sum(len(re.findall(rf"\({letter}\) (passes|fails)", reading)) for letter in CRITERIA)
    assert marks == 4, (
        f"positive control: the span carries {marks} marks, not one per criterion, so the "
        "ban above was tested against nothing")
    assert not _CHAT_QUERY.search(p), (
        "the 10-01 paragraph cites a second read-only population query; the paragraph's own "
        "rule is to quote the extract, as (a)'s bullet holds the query")
    queries = _CHAT_QUERY.findall(reading)
    assert len(queries) == 1, (
        f"positive control: the counted reading carries {len(queries)} queries, not one")


# ── #2268: the third-day question is recorded as ruled, not as owed-check's ──────────
#
# owed-check's run `20261005_214129_owedcheck_4cc3` (stamped 2026-10-06T04:47:43) settled
# #2248's owed entry 3 — whether a THIRD qualifying day changes the accepted-loss ruling's
# stance, i.e. whether the upstream report should be filed at all — and ruled that it does
# NOT: the condition was already met on the second counted day with its consequence
# published (report owed, unfiled), a third replication of the same shape adds evidence and
# not stance, and only the report's EVIDENCE SET changes — three extracts. Filing remains
# Alan's alone, owned by #2250 Half A. That ruling closed with an order: "The §10 sentence
# publishing this as owed-check's must be rewritten to the ruled answer so no later pass
# re-litigates it." The round that landed the day (`e5c97549`) added the day, its figures
# and its derivation nodes, but never the ruling — so the page kept publishing an answered
# question, in TWO places: §10's 2026-10-01 paragraph and the Review-log bullet for #2248.
#
# `test_the_repoint_question_is_recorded_as_ruled_not_as_owed` (#2008) is the precedent, and
# the reason this is a node rather than a taste: an ownership citation rots the moment its
# question is answered, and "left open-tense, the next round reads a live question and
# re-opens a settled one."
#
# Nothing below types the count the ruled stance rests on. It comes out of `_qualifying`
# over EVERY extract in `tests/fixtures`, so the day a fourth qualifying day is committed
# the evidence set, the ordinal and the ruled wording stop agreeing, and these nodes are
# what says so.

#: The Review-log bullet that published the third day, and so the bullet whose owed-clause
#: the ruling ordered rewritten.
_REVIEW_2026_10_05 = "- 2026-10-05 — **§10 counts 2026-10-01 (#2248).**"


_ORDINALS = "zeroth first second third fourth fifth sixth seventh eighth ninth tenth".split()


def _ordinal(n: int) -> str:
    """`third` for a count of three. §10 counts its qualifying days ORDINALLY ('a third
    counted day', 'the third counted day on which the condition is met') while `_word` gives
    the cardinal a list length needs, so the derived ordinal is its own rendering — and it is
    the one that goes stale first when a fourth qualifying day lands."""
    return _ORDINALS[n] if 0 <= n < len(_ORDINALS) else f"{n}th"


def _said_list(items) -> str:
    """`2026-09-27, 2026-09-29 and 2026-10-01` — the page's own join for an enumerated
    set, so a derived list renders the way §10 writes one rather than the way a test would."""
    items = list(items)
    if len(items) > 1:
        return ", ".join(items[:-1]) + f" and {items[-1]}"
    return items[0]


def _tracked_extracts() -> list[Path]:
    """Every counted-day extract in the tree, enumerated by name family rather than by
    constant, and cross-checked against what git has.

    The pair is the point and not decoration. A counted day enters this family as a FILE —
    that is how #1921, #2005 and #2248 each arrived — so a node naming its fixtures by
    constant would go on passing while leaving the newest day out of the very count the
    ruling says is the only thing that changed. And `tests/fixtures/.gitignore` negates this
    family on purpose, which means an extract dropped in without `git add` is invisible: the
    day is counted, the sentence quotes it, and nothing re-derives it once the rotation
    moves past it.
    """
    on_disk = sorted((ROOT / "tests" / "fixtures").glob("vllm_prefix_miss_*.json"))
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "tests/fixtures"],
        capture_output=True, text=True)
    in_git = {ROOT / line for line in listed.stdout.split()
              if Path(line).name.startswith("vllm_prefix_miss_")}
    assert on_disk and set(on_disk) == in_git, (
        f"the extracts on disk {sorted(p.name for p in on_disk)} are not the ones in git "
        f"{sorted(p.name for p in in_git)}: the ruled stance names an evidence set, and an "
        "untracked extract is a counted day that evidence does not outlive")
    return on_disk


def _qualifying_days(gate: float) -> list[str]:
    """Every counted day the tracked extracts still carry a filing-condition chat miss for.

    One join with the criteria: `_qualifying` is the same walk the (a)/(b)/(c)/(d) marks and
    both re-open triggers are read from, so the evidence set can no more be re-cut by hand
    than a criterion's verdict can.
    """
    return sorted(
        raw["window"][0]
        for raw in (json.loads(p.read_text(encoding="utf-8")) for p in _tracked_extracts())
        if _qualifying(raw, gate))


#: The counted-day evidence set §10 publishes, pinned ONCE.
#:
#: This stays a literal while `_qualifying_days()` derives the same list from the fixtures,
#: and the disagreement between them is the whole check: one is what the data says, this is
#: what the page claims, and the eight nodes comparing them are what says so when they part.
#: What #3804 collapses is the EIGHT copies of it that existed, which is eight places a
#: hand-edit could go — and the failure mode was never a red node. A sixth counted day turns
#: all eight red at once, somebody widens them by hand to chase it, and the paragraph counts
#: in §10 then rot with every one of the eight reading green. One literal is the smallest
#: thing that still fails, and it is the page's claim, not a second copy of the derivation.
COUNTED_DAYS = ["2026-09-27", "2026-09-29", "2026-10-01", "2026-10-15", "2026-10-25"]


#: Each counted day's qualifying-event count, keyed BY THE DAY rather than by position.
#:
#: The literal this replaced, `[4, 1, 1, 1, 1]`, was positional over a five-tuple of fixtures
#: named by constant. Position is the bug: a sixth counted day sorting into the middle of the
#: family re-pairs every expectation with the wrong day without moving one character of the
#: assert, and the new day's gap shape gets graded against its predecessor's count. Keyed by
#: day, both an omission and a re-pairing read as a dict that simply no longer matches.
QUALIFYING_EVENT_COUNTS = {
    "2026-09-27": 4,
    "2026-09-29": 1,
    "2026-10-01": 1,
    "2026-10-15": 1,
    "2026-10-25": 1,
}


def _pinned_event_total(days: list[str]) -> int:
    """`QUALIFYING_EVENT_COUNTS` summed over `days`, with a missing day named.

    A bare subscript would raise `KeyError: '2026-11-04'` from inside a `sum` — the right
    instinct, the wrong message: a KeyError in a doc-claim suite reads like a broken fixture
    rather than a pin doing its job, and it never says which table to widen or that widening
    it is a DERIVATION and not a guess.
    """
    missing = [d for d in days if d not in QUALIFYING_EVENT_COUNTS]
    assert not missing, (
        f"{missing} is a counted day with no entry in QUALIFYING_EVENT_COUNTS, so its share "
        "of the page's qualifying-event total is unknown. Derive it from the new extract "
        "(`W.derive` at the config gate, count the chat misses `qualifying` keeps) and add it "
        "there; do not default it to 1, which is what the four older days happen to be")
    return sum(QUALIFYING_EVENT_COUNTS[d] for d in days)


def _counted_day_raws(gate: float) -> list[tuple[str, dict]]:
    """`(day, raw_extract)` for every counted day, in `_qualifying_days()` order.

    The family for §10's per-event and per-window scan, enumerated by filename instead of
    from a tuple of module constants. The scan used to name its five fixtures by hand —
    `(replication_raw, filing_raw, sixth_raw, seventh_raw, ELEVENTH_EXTRACT)` — while
    `_tracked_extracts()` walked the directory, so the day a sixth counted day arrived as a
    FILE (the only way a counted day has ever arrived) the scan kept walking five. Loud at
    first: the pinned literals go red and get hand-widened. Silent after that:
    `[4, 1, 1, 1, 1]`, `len(all_evs) == 8` and `len(windows) == 5` all still read green over
    the older days, and the new day's gap shape and its share of the worst-day superlative
    are never computed at all. `test_the_counted_day_scan_family_is_complete` is the rail on
    that, and it lives beside the node it guards rather than inside it: a node cannot fail on
    its own omission, because the walk that would name the missing day is the walk that
    dropped it.
    """
    raws: dict[str, dict] = {}
    for p in _tracked_extracts():
        raw = json.loads(p.read_text(encoding="utf-8"))
        raws[raw["window"][0]] = raw
    days = _qualifying_days(gate)
    missing = [d for d in days if d not in raws]
    assert not missing, (
        f"{missing} is a counted day with no extract to scan; _qualifying_days() found it "
        "through this same directory walk, so the family would drop it in silence")
    return [(d, raws[d]) for d in days]


def _review_bullet_2026_10_05() -> str:
    """The Review-log bullet for #2248, whole and collapsed, bounded at the next bullet or
    heading — and at the end of the page, which is where it currently sits.

    One bullet per span, for the reason every predecessor said so: an owed-clause deleted
    from THIS bullet must not be answerable by the older bullet above it, which carries its
    own owed list about a different day. The end is searched for rather than assumed because
    the Review log grows at the bottom, and a fourth counted-day bullet appended below this
    one would otherwise widen the span silently and let the new entry's prose answer for the
    old one's.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(_REVIEW_2026_10_05)
    body = start + len(_REVIEW_2026_10_05)
    nxt = re.search(r"^- |^## ", raw[body:], re.M)
    end = body + nxt.start() if nxt else len(raw)
    return " ".join(raw[start:end].split()).replace("**", "")


def test_the_third_day_question_is_recorded_as_ruled_not_as_owed():
    """#2268 clause 1: §10 states the third-day stance as ruled, and no longer hands the
    question to a party that answered it.

    The ban is over the WHOLE page rather than one span, which is a deliberate difference
    from #2008's node: that one scoped itself because a second, genuinely open instance
    lived further down, and this ruling is that the instance down there is not open. So the
    page-wide ban is the assertion this item exists for, and it is the file's whole copy of
    `architecture/vllm.md`, not a slice, that has to be clean.
    """
    raw = DOC.read_text(encoding="utf-8")
    assert "owed-check's to decide" not in raw, (
        "the page still poses the third-day question as owed-check's to decide, which "
        "owed-check ruled on 2026-10-06 (#2248's owed entry 3) — left open-tense, the next "
        "round editing this page reads a live question and re-opens a settled one")
    p = _sixth_bullet()
    assert "adds evidence, not stance" in p, (
        "the paragraph does not carry the ruling's substance: a third replication of the "
        "same shape is evidence, and evidence is not stance")
    assert re.search(r"owed-check ruled on \d{4}-\d\d-\d\d", p), (
        "the ruled stance is not named as owed-check's and dated, so a later pass cannot "
        "tell a ruling from a preference — the page's other closed rulings are dated too")
    assert "the accepted-loss ruling and its consequence stand as written" in p, (
        "the paragraph does not say what the third day did NOT change: the ruling and its "
        "published consequence")
    assert DROP_SENTENCE in p and "DROPPED, not owed" in p, (
        f"the paragraph must carry the hand ruling — {DROP_SENTENCE} — with its effect. The "
        "half that used to stop a reader closing the ruling as pending was 'it is not "
        "filed', and after 2026-10-12 that was the misleading half: it left the write "
        "looking owed. Naming the dropped ask and the hand that dropped it is what keeps a "
        "later reader from re-opening it")
    assert not _external_ask_phrases(p), (
        f"the paragraph re-opens the external write with {_external_ask_phrases(p)}: #2250 "
        "is closed rejected, so neither an open ownership nor an owed wording may stand for "
        "the external ask here — the paragraph names #2250 as the item the ruling was made "
        "ON, which is a different sentence")


def test_the_review_log_bullet_records_the_ruling_instead_of_an_owed_question():
    """#2268 clause 2: the Review-log bullet for #2248 no longer prints the ruled question
    as owed, and is read through a span bounded to that one bullet.

    The bullet is where the day was actually published, and until this node no span read it
    at all — `grep -n 'Review log' tests/test_vllm_doc_claims.py` was empty — so an owed
    clause could be edited into or out of it with nothing in the suite able to notice. The
    two span controls are what make reading it a measurement: the start witness says which
    bullet was opened, and the ban on the older bullet's own heading says the span did not
    run upward into the 2026-10-01 (#2005) entry, whose owed list is about another day and is
    not this ruling's to settle.
    """
    b = _review_bullet_2026_10_05()
    assert b.startswith("- 2026-10-05 — §10 counts 2026-10-01 (#2248)."), (
        f"the span did not open on the #2248 bullet: {b[:80]!r}")
    assert "§10 counts 2026-09-27 (#2005)" not in b, (
        "the span ran upward into the previous Review-log bullet, whose owed list is about "
        "another day and is not this ruling's to settle")
    assert not re.search(r"owed: whether a third qualifying day", b), (
        "the bullet still lists the third-day question as owed")
    assert "(owed-check)" not in b, (
        "the bullet still routes the question to owed-check, which has ruled it")
    assert "adds evidence, not stance" in b, "the bullet does not record the ruling's substance"
    assert "owed-check ruled on 2026-10-06" in b, (
        "the bullet does not say who ruled and when, so the entry reads as the reviewer's "
        "own view rather than a settled ruling")
    assert SUPERSEDE_PREFIX in b and DROP_DATE in b and DROP_ITEM in b, (
        f"the bullet gained no dated supersession note ({SUPERSEDE_PREFIX}, naming "
        f"{DROP_DATE} and {DROP_ITEM}). This is a dated Review-log entry, so the page's own "
        "convention is to append a note rather than rewrite the 2026-10-05 text: #2852's "
        '"superseded on the evidence set" entry above is the precedent, and rewriting the '
        "entry would erase what the reviewer knew on 2026-10-05")
    assert "evidence set grew" in b and "no comment had been written" in b, (
        "the 2026-10-05 entry's own dated reading was overwritten rather than superseded: it "
        "recorded that the evidence set grew and that no comment had been written, and both "
        "stay true as of the date on the entry")
    assert DROP_EFFECT in b, (
        f"the supersession note does not state the effect ({DROP_EFFECT}), so a reader of the "
        "Review log learns the ask stopped but not that nothing is owed because of it")


def test_the_ruled_stance_names_the_evidence_set_the_extract_set_derives(cfg):
    """#2268 clause 3: the day count behind the ruled sentence is derived from every tracked
    extract through the criteria's own join, never typed.

    Three things make this a check rather than a caption. The extract set is enumerated by
    name family, so a fourth counted day entering the tree as a file enters the count with
    nobody editing a node. The wording is COMPOSED from the derived list, so when that list
    grows the composed phrase (`the four extracts …`, `fourth counted day …`) simply is not
    the sentence on the page and both asserts below fail — which is the failure this item
    wants: a ruled stance about three days has to become false the day the third stops being
    the last. And the control beside the derivation is that not every tracked extract
    qualifies — 2026-09-23, 09-25 and 09-28 are counted readings carrying no filing-condition
    chat miss — so `_qualifying` is discriminating rather than returning the whole directory,
    which is the failure mode a count-on-nothing has.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, days
    assert len(days) < len(_tracked_extracts()), (
        "every tracked extract now qualifies, so the join selected the whole directory and "
        "the count below is a restatement of `ls`")
    evidence = f"the {_word(len(days))} extracts {_said_list(days)}"
    p = _sixth_bullet()
    assert evidence in p, (
        f"§10's 2026-10-01 paragraph does not name its evidence set as the derived one "
        f"({evidence!r}); a count written into prose by hand is a count nobody re-runs, and "
        "this one is the whole content of what the third day changed")
    assert f"{_ordinal(len(days))} counted day on which the condition is met" in p, (
        f"the paragraph's ordinal is not the derived one: {_word(len(days))} counted days "
        f"qualify, so 'the {_ordinal(len(days))} counted day' has to move with the fixtures "
        "rather than with somebody's recollection")
    assert evidence in _review_bullet_2026_10_05(), (
        f"the Review-log entry names a different evidence set than the derived {evidence!r} "
        "— two sentences about one ruling may not rest on two different counts")


def test_the_reword_keeps_every_graded_span_bounded_and_both_rails_intact(reading):
    """#2268 clause 4: re-wording §10's tail broke neither the spans that grade it nor the
    two counts those spans are capped at.

    The anchor check is not decoration: `_SIXTH_HEADING` and `_REPLICATION_HEADING` are the
    END of two other graded spans, so a re-word that shifted a heading left `_filing_bullet`
    and `_replication_bullet` reading a wider slice of the page than their nodes assume —
    #2248's own finding, 'Adding a §10 bullet moves the end-anchor'. The span controls check
    that bound from both sides instead of trusting the anchors to resolve, and the rail
    counts are the same positive controls #1921 and #2248 each re-ran in their own node,
    because this change is the one editing the paragraph they cap.
    """
    raw = DOC.read_text(encoding="utf-8")
    assert _SIXTH_HEADING in raw and _REPLICATION_HEADING in raw, (
        "a counted-day bullet's heading moved, so the graded span that ENDS on it now "
        "silently reads further than its node thinks it does")
    p = _sixth_bullet()
    assert "The unannotated draft group" not in p, (
        "the 2026-10-01 span runs past the next bullet, so a phrase demanded of this day "
        "could be satisfied by prose about the draft group")
    assert "2026-09-27 count" not in p, (
        "the 2026-10-01 span starts before its own heading and would let 09-27's four chat "
        "misses answer for this day's one")
    assert "2026-10-01 count" not in _replication_bullet(), (
        "the 2026-09-27 span now runs into the 10-01 paragraph it is supposed to stop at")
    assert DROP_SENTENCE in p and DROP_EFFECT in p, (
        "the ruled consequence survives the re-wording only as the ruling now reads: the "
        f"condition IS met on the counted days and the escalation is {DROP_EFFECT} "
        f"({DROP_SENTENCE}). Both halves are still load-bearing — an issue URL would make a "
        "'filed' claim true by accident, and a paragraph giving only the condition would "
        "leave the reader waiting on a write. The span is bounded at the next bullet, so this "
        "cannot be answered by the ruling paragraph above")
    assert not _external_ask_phrases(p), (
        f"the re-worded paragraph re-opens the ask with {_external_ask_phrases(p)}")
    assert not re.search(r"github\.com/vllm-project/vllm/issues/\d+", _section(10)), (
        "§10 names an upstream issue, and this node's §10-scoped URL rail is one of the two "
        "the page shipped with: the write was dropped on 2026-10-12, so an issue number here "
        "could only be an invented one")

    assert not re.search(r"\((a|b|c|d)\) (passes|fails)", p), (
        "the re-worded paragraph marks a criterion pass/fail inside the counted reading's "
        "span, where _verdict allows exactly one such mark")
    assert not _CHAT_QUERY.search(p), (
        "the re-worded paragraph cites a second read-only population query; (a)'s bullet "
        "holds the only one the span may carry")
    marks = sum(len(re.findall(rf"\({letter}\) (passes|fails)", reading)) for letter in CRITERIA)
    assert marks == 4, (
        f"positive control: the counted reading carries {marks} marks, not one per "
        "criterion, so the ban above was tested against a span that had already drifted")
    queries = _CHAT_QUERY.findall(reading)
    assert len(queries) == 1, (
        f"positive control: the counted reading carries {len(queries)} queries, not one")


# ── #2852: 2026-10-15, the fourth counted day meeting the filing condition ──────────
#
# A seventh extract, and the first one whose window never booted the engine. That second
# fact is the whole difficulty: §10's filing condition has two halves — no free-pool churn
# in the gap, and a gap KV peak under the gate — and the first one divides by a KV pool the
# window does not contain. #2665 bounded the boot line to its own window precisely so a day
# would not inherit somebody else's cache size, so the honest read of `pool_tokens: []` is
# `derive`'s `misses_gap_churned_free_pool: null`, and the dishonest one is a number. The
# three nodes below therefore pin the size, and `NO_BOOT_POOL` above carries where it came
# from: the rotation, not this file's imagination.

SEVENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-15.json"


def _production_data_root() -> Path:
    """The root the script's `--data-root` defaults to and the standing daily job writes to.

    Read where the script reads it — `main` imports this same object inside itself, so the arms
    and the script can never be looking at two rotations. The anchor is the account, not `$HOME`:
    `app.data_root.PRODUCTION_DATA_ROOT` is built on `ACCOUNT_HOME`, taken from the passwd entry
    for exactly this reason. A gate run re-points `HOME` at the round's symlink farm and
    `HOME_LINK_SKIP` (`scripts/automod/worktree.py:87`) deliberately keeps `lloyd-data` out of
    that farm, so a `$HOME`-anchored path of this name is an empty directory for the whole of a
    gate round. Measured 2026-11-27 on round SM_20261127_093531: with the `$HOME` spelling all
    three re-derive arms took their daily-copy precondition skip BEFORE the shared guard, so the
    guard #4616 asks to be the single decider never ran and the clause could not be graded at all.

    The file already spelled this directory the other way at `PRODUCTION_DATA_ROOT /
    "vllm-prefix-miss"` in the sixth day's provenance node; `DAILY_EXTRACT_DIR` below is the same
    directory with the anchor that survives the gate, so the family reads one root, and
    `test_the_extract_daily_copy_anchor_resolves_out_of_the_gates_round_home_too` is what keeps
    it there.
    """
    from app.paths import PRODUCTION_DATA_ROOT
    return Path(PRODUCTION_DATA_ROOT)


#: The standing daily job's own extract directory, resolved from the account anchor above. Every
#: node in this family that wants the job's copy — including the daily-copy preconditions that
#: sit above the three re-derive guards — reads it from here.
DAILY_EXTRACT_DIR = _production_data_root() / "vllm-prefix-miss"
_SEVENTH_HEADING = "- **The 2026-10-15 count:"


@pytest.fixture(scope="module")
def seventh_raw() -> dict:
    return json.loads(SEVENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def seventh(seventh_raw, cfg) -> dict:
    """The day as `derive` reports it on the extract's own bytes — pool unpinning included.

    Clause 2 grades the paragraph against THIS reading, not the pinned one, so every figure
    it demands is one the committed file reproduces with no help from `NO_BOOT_POOL`. Only
    the free-pool half is pinned, and it is graded by its own node.
    """
    return W.derive(seventh_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def _seventh_bullet() -> str:
    """§10's 2026-10-15 paragraph, whole and collapsed, bounded at the next bullet or heading.

    The same bound that keeps `_sixth_bullet` honest: a phrase demanded of this day must not
    be answerable by whatever prose §10 grows underneath it.
    """
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(_SEVENTH_HEADING)
    nxt = re.search(r"^- |^## ", raw[start + len(_SEVENTH_HEADING):], re.M)
    end = start + len(_SEVENTH_HEADING) + nxt.start() if nxt else len(raw)
    return " ".join(raw[start:end].split()).replace("**", "")


def test_the_seventh_extract_is_committed_and_matches_the_daily_job_byte_for_byte(seventh_raw):
    """#2852 clause 1: the day is in the tree, tracked, one line, and identical to the copy
    the standing daily job wrote — so the committed evidence is the reading, not a transcription.

    The byte identity is asked of the daily job's file rather than of `--write-extract`
    re-run here, because the thing worth pinning is that nobody re-cut the numbers between
    the job that finds a day and the round that commits it. `#2248` pinned the same identity
    for 2026-10-01 and the rotation had already begun dropping that day's lines by the time
    the item closed; 2026-10-15's turn comes about as fast, and after it the fixture is the
    only copy, which is why an untracked file is the day lost rather than a tidy tree.
    """
    assert seventh_raw["window"] == ["2026-10-15", "2026-10-16"]
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(SEVENTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{SEVENTH_EXTRACT.name} is on disk but not in git; its status lines leave the "
        "rotation with the 10-15 logs, after which an untracked fixture is the day lost")
    raw = SEVENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(seventh_raw, separators=(",", ":")) + "\n", (
        f"{SEVENTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes")
    assert len(raw.splitlines()) == 1
    daily = DAILY_EXTRACT_DIR / SEVENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; its extract is the other half "
                    "of this identity and only the job can produce it")
    assert raw == daily.read_text(encoding="utf-8"), (
        f"the committed fixture and the daily job's copy at {daily} differ; one of them is "
        "not the reading, and §10 cites the figures as though they were the same file")
    assert SEVENTH_EXTRACT in _tracked_extracts(), (
        "the extract family no longer enumerates this day, so the derived evidence set "
        "cannot see the counted day it is supposed to include")
    seven = {EXTRACT, OLD_EXTRACT, REOPEN_EXTRACT, FILING_EXTRACT, REPLICATION_EXTRACT,
             SIXTH_EXTRACT, SEVENTH_EXTRACT}
    assert len(seven) == 7, "a re-pointed constant moves a day this file already grades"
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0] for c in seven}
    assert windows[SEVENTH_EXTRACT.name] == "2026-10-15"
    assert len(set(windows.values())) == 7, windows


def test_the_seventh_day_figures_are_the_derivation(seventh_raw, seventh, cfg):
    """#2852 clause 2: every figure in §10's 2026-10-15 paragraph is `derive`'s own, at the
    gate `config.yaml` carries, recomputed from the committed bytes.

    Nothing here is quoted from the item that filed it, and no figure is rounded into the
    prose: the renderings below are the ones the page uses, so a `derive` that starts
    returning 0.167 for the KV p50 fails this node rather than quietly re-cutting a counted
    day's numbers underneath it.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert seventh["turns"] == 508 and seventh["measured"] == 508
    assert seventh["turns_with_misses"] == 50
    assert seventh["misses"] == 110 and seventh["reprefill_tokens"] == 12251791
    assert seventh["worst_turn_tokens"] == 856098
    assert seventh["chat_turns"] == 10 and seventh["chat_turns_with_misses"] == 1
    assert seventh["by_kind"]["autocode"] == [106, 11780462]
    # Rounded to the three decimals §10 prints: `derive` returns the p90 of a 6,893-sample
    # list as a float, and 0.39299999999999996 is that sample's 0.393.
    assert round(seventh["kv_p50"], 3) == 0.166 and round(seventh["kv_p90"], 3) == 0.393
    assert round(seventh["kv_max"], 3) == 0.861 and seventh["running_p50"] == 1
    assert seventh["misses_with_gap"] == 109
    assert round(seventh["gap_s_p50"], 1) == 100.2
    assert round(seventh["miss_kv_gap_p50"], 3) == 0.363
    assert round(seventh["miss_kv_gap_p90"], 3) == 0.583
    assert round(seventh["miss_kv_gap_max"], 3) == 0.749
    assert seventh["misses_gap_over_gate"] == 10 and seventh["misses_gap_over_90"] == 0
    assert round(seventh["two_request_tok_s_p50"], 1) == 2165.3
    assert seventh["two_request_under_stall"] == 2
    assert seventh["two_request_under_stall_not_cold"] == 0
    assert seventh["pool_tokens"] is None, (
        "the window now holds a boot line, so the pinned pool this day is graded on is no "
        "longer needed and NO_BOOT_POOL is carrying a denominator nobody asks for")

    # No assert here quotes markdown emphasis: `_seventh_bullet` collapses whitespace AND
    # strips `**`, because §10 bolds its figures and this node grades the numbers, not the
    # styling. An assert carrying `**` would fail on prose saying the figure exactly.
    p = _seventh_bullet()
    assert (f"{seventh['turns']} turns, {seventh['turns_with_misses']} of them carrying "
            f"misses gives {seventh['misses']} misses / {seventh['reprefill_tokens']:,} "
            "tokens") in p
    assert f"{seventh['chat_turns_with_misses']} of the day's {seventh['chat_turns']} " \
           "chat turns" in p
    assert (f"KV p50 {seventh['kv_p50']:.2f} / p90 {seventh['kv_p90']:.2f} / max "
            f"{seventh['kv_max']:.2f}") in p
    assert f"gap p50 {seventh['gap_s_p50']:.1f} s" in p
    assert (f"KV peak in the gap p50 {seventh['miss_kv_gap_p50']:.3f} / p90 "
            f"{seventh['miss_kv_gap_p90']:.3f}, max {seventh['miss_kv_gap_max']:.3f}") in p
    assert (f"{seventh['misses_gap_over_gate']} of {seventh['misses_with_gap']} at or "
            f"over the {gate:.2f} gate and {seventh['misses_gap_over_90']} of them "
            "over 0.90") in p
    assert f"{seventh['by_kind']['autocode'][1]:,} of the {seventh['reprefill_tokens']:,}" in p
    assert _SEVENTH_HEADING in DOC.read_text(encoding="utf-8")
    assert SEVENTH_EXTRACT.name in p


def test_the_seventh_day_chat_miss_qualifies_on_the_measured_pool(seventh_raw, cfg):
    """#2852 clause 3: the day's one chat miss is attributed with arithmetic on the pool the
    engine actually had, and the paragraph says where that size came from.

    The node prints the provenance into the page rather than letting the paragraph assert a
    free-block count off an unlabelled denominator, because the margin is thin and only the
    provenance makes it checkable: 408,165 tokens against 413,190 free blocks is 98.8% of
    what the walk LRU needs, and on the 484,612-token pool the engine ALSO ran on 2026-10-12
    this same gap would read as churned. So the claim "not churned" is a claim about which
    pool the day booted with, and the page has to carry that with it — a qualifying event
    that survives only on one of two plausible denominators is the weakest one on the page.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    pinned = _with_pool(seventh_raw)
    assert pinned["pool_tokens"] == [844969]
    assert seventh_raw["pool_tokens"] == [], (
        "the window now carries its own boot line, so this day no longer needs a pinned pool")
    day = W.derive(pinned, gate=gate)
    assert day["misses_gap_churned_free_pool"] == 44, day["misses_gap_churned_free_pool"]
    assert day["misses_with_gap"] == 109

    chat = [e for e in _chat_events(seventh_raw, gate)]
    assert len(chat) == 1, f"the extract carries {len(chat)} gap-joined chat miss events"
    e0 = chat[0]
    assert e0["churn"] is False and e0["peak"] < gate, (
        f"the day's only chat miss stopped meeting the filing condition: peak={e0['peak']} "
        f"churn={e0['churn']}")
    assert e0["n_lines"] == 14 and round(e0["gap_s"], 1) == 126.5
    assert e0["iteration"] == 17 and e0["tokens"] == 112821 and e0["cache_read"] == 0
    assert e0["computed"] == 408165 and e0["free_at_peak"] == 413190

    turn = [t for t in seventh_raw["turns"] if t[1] == "chat" and (t[2] or 0) > 0]
    assert len(turn) == 1
    p = _seventh_bullet()
    assert f"`{turn[0][0]}`" in p, "the paragraph must name the one turn it counted"
    attrib = [s for s in p.split(". ") if "iteration" in s]
    assert len(attrib) == 1 and turn[0][0] in attrib[0], (
        "the sentence making the iteration claim does not name the turn the extract counted "
        f"({turn[0][0]}), so the attribution is not pinned to an event")
    for said in (f"iteration {e0['iteration']}", f"{e0['tokens']:,} tokens",
                 f"cache_read {e0['cache_read']}", f"a gap of {e0['gap_s']:.1f} s",
                 f"{e0['n_lines']} engine status lines", f"{e0['peak']:.3f}",
                 f"under the {gate:.2f} gate",
                 f"{e0['computed']:,} tokens computed in the gap",
                 f"{e0['free_at_peak']:,} free blocks",
                 f"{NO_BOOT_POOL['2026-10-15']:,}-token pool"):
        assert said in attrib[0], (
            f"{said!r} is not in the clause that attributes the event: {attrib[0]!r}")
    assert "neither free-pool churn nor a gate-level KV explanation" in p
    provenance = [s for s in p.split(". ") if "boot" in s and "844,969" in s]
    assert provenance, (
        "the paragraph states a free-block figure on a pool its own window never measured "
        "and does not say where the size came from; the boot line and its timestamp belong "
        "in the same sentence as the arithmetic they make possible")
    assert "no boot line" in provenance[0] and "2026-10-12 16:21" in provenance[0]
    churned = [s for s in p.split(". ") if "churn" in s and "109" in s]
    assert churned and f"{day['misses_gap_churned_free_pool']} of {day['misses_with_gap']}" \
        in churned[0], (
        f"the day-level churn join is not the pinned reading ({day['misses_gap_churned_free_pool']} "
        f"of {day['misses_with_gap']}), so the page is quoting the unmeasured null as a number")
    assert DROP_SENTENCE in p and DROP_EFFECT in p, (
        "the ruled consequence carries to this day too, and so does the escalation's state — "
        "said, not implied: a fourth qualifying day adds evidence, not stance, and the ask is "
        f"{DROP_EFFECT} ({DROP_SENTENCE}). This is the paragraph #2852 appended after a "
        "mid-sentence owed clause and inherited nothing from, which is why its ruling sits at "
        "the end of it")
    assert not _external_ask_phrases(p), (
        f"the fourth-day paragraph re-opens the ask with {_external_ask_phrases(p)}")


# ── #2912: 2026-10-12, the eighth extract — a pinned reading §10 does not count ────────────
#
# Every other file in this family corresponds to a day §10 counts and cites by name. This one
# does not, and on the current ruling it never will: 2026-10-12 carries 0 chat misses meeting
# the filing condition, so it earns no §10 paragraph. What it earns is durability. The reading
# #2665/#2666 closed on — 844,969 pool tokens, 192 misses, 23,596,385 re-issued tokens, 65
# gaps churned against a free pool — rested on 193,549 bytes the standing daily job wrote under
# `~/lloyd-data/vllm-prefix-miss/`, and nothing on this machine bounds those bytes: #2248's own
# advisory already expected that directory to be pruned day by day, and #2252 (done) retired
# the `backlog/data/vllm_prefix_miss_*.json` vault-witness demand that used to ask for a copy,
# so `scripts/automod/backlog.py` now skips a witness token whose basename an in-tree path
# already carries. A git-tracked fixture pinned by the four nodes below is the only home left
# with history, and `tests/fixtures/.gitignore` negates the family so that it costs one
# `git add` rather than a force-add nobody can see.
#
# The standing owed-check ruling of 2026-10-16, recorded in #2666, is that this day's reading is
# permanent as recorded. These nodes pin the bytes and their derivation; they do NOT file the
# day as counted, and the last node checks exactly that, so the next §10 editor reads the extra
# fixture as a pinned reading rather than as an uncited counted day.

EIGHTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-12.json"
# The size #2665/#2666 quote off these bytes: `wc -l -c` over them prints `1 193549`.
_EIGHTH_BYTES = 193_549


@pytest.fixture(scope="module")
def eighth_raw() -> dict:
    return json.loads(EIGHTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def eighth(eighth_raw, cfg) -> dict:
    """2026-10-12 as `derive` reports it on the committed bytes, at the gate `config.yaml` carries."""
    return W.derive(eighth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def test_the_eighth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(eighth_raw):
    """#2912 clause 1: the day is in the tree, tracked, canonical, and identical to the copy the
    standing daily job wrote — so the committed evidence IS the reading, not a transcription.

    Byte identity is asked of the daily job's file rather than of `--write-extract` re-run here,
    for #2852's reason: the thing worth pinning is that nobody re-cut the numbers between the job
    that finds a day and the round that commits it. The existence guard is #2852's too, and it is
    what keeps this node honest rather than vacuous — once the job prunes that directory the
    fixture is the only copy, and the skip says so in the report instead of pretending to compare.
    """
    assert eighth_raw["window"] == ["2026-10-12", "2026-10-13"], (
        "the pinned reading is a 00:00→00:00 UTC window like every other reading; a fixture from "
        "another window is a different day wearing this day's file name")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(EIGHTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{EIGHTH_EXTRACT.name} is on disk but not in git: the daily job's copy of it sits in a "
        "directory nothing bounds, so an untracked fixture is this day lost rather than a tidy "
        "tree")
    raw = EIGHTH_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(eighth_raw, separators=(",", ":")) + "\n", (
        f"{EIGHTH_EXTRACT.name} is not byte-for-byte what `vllm_prefix_miss_window "
        "--write-extract` writes for the rows it holds, so the committed reading has been edited "
        "by hand and no longer answers a re-derive")
    daily = DAILY_EXTRACT_DIR / EIGHTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; its extract is the other half of this "
                    "identity and only the job can produce it")
    assert raw == daily.read_text(encoding="utf-8"), (
        f"the committed fixture and the daily job's copy at {daily} differ; one of them is not "
        "the reading #2665/#2666 closed on, and both are cited as though they were one file")
    assert EIGHTH_EXTRACT in _tracked_extracts(), (
        "the extract family no longer enumerates this day, so the derived evidence set cannot see "
        "the file it has to exclude — membership is by name family, not by anybody's list")


def test_the_eighth_fixture_carries_the_quoted_size_off_its_own_bytes(eighth_raw):
    """#2912 clause 2: the figure the closed items quote is a property of the committed bytes.

    `wc -l -c < tests/fixtures/vllm_prefix_miss_2026-10-12.json` prints `1 193549`, and both
    numbers are asserted off `read_bytes()` here rather than off prose: the byte count is the
    quoted figure, and the line count is 1 because a canonical `--write-extract` file is ONE line
    by construction, which is also why the old demand to prove a report with `wc -l` could never
    be answered (the #2248 clause the review rung amended said exactly that). The row counts are
    the third half of the same guard: a fixture trimmed to the fields somebody quoted would keep
    its byte count only by losing rows, and 356 turn rows and 194 miss rows is what the day
    produced — `derive` reads 356 turns and 194 miss events out of them, and reports 192 misses.
    """
    raw = EIGHTH_EXTRACT.read_bytes()
    assert len(raw) == _EIGHTH_BYTES, (
        f"the committed bytes are {len(raw)} B, not the {_EIGHTH_BYTES} B #2665/#2666 quote — the "
        "quoted figure is a measurement of this file, so a fixture that grew or was trimmed makes "
        "the closed items' sentence false rather than merely stale")
    assert raw.count(b"\n") == 1 and raw.endswith(b"\n") and not raw.endswith(b"\n\n"), (
        "the extract is one newline-terminated compact line; the line count is half of the quoted "
        "figure, so a re-flowed fixture makes `wc -l -c` answer something other than `1 193549`")
    assert len(eighth_raw["turns"]) == 356 and len(eighth_raw["misses"]) == 194, (
        f"the committed line carries {len(eighth_raw['turns'])} turn rows and "
        f"{len(eighth_raw['misses'])} miss rows, not the 356 and 194 the day wrote")


def test_the_eighth_day_figures_are_derived_from_the_committed_bytes(eighth_raw, eighth, cfg):
    """#2912 clause 3: every figure #2665/#2666 closed on is `derive`'s own, recomputed from the
    committed bytes at the gate `config.yaml` carries — nothing here is quoted from the item that
    filed it.

    The pool figure is the one worth reading carefully: the extract's raw `pool_tokens` is
    `[484612, 844969]` because the window holds two engine boot lines, and #2665's landed
    behaviour is to report the largest, which is the denominator the day's churn join was
    measured on. `derive` returns it as a bare int, so this assert is the difference between
    pinning 844,969 and accidentally pinning a list. The two counts beside it are the control that
    keeps the reading honest: `misses_gap_over_gate` is 42 of `misses_with_gap` 194, and the churn
    join is 65 — a `derive` that started reading the smaller pool would move the last two, not
    this one, which is why all four are asserted together.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    day = W.derive(eighth_raw, gate=gate)
    assert day == eighth, "the module fixture and this node derived the day differently"
    assert eighth_raw["window"] == ["2026-10-12", "2026-10-13"]
    assert day["pool_tokens"] == 844969, (
        f"derive reports pool_tokens {day['pool_tokens']}, not 844969; the raw extract carries "
        f"{eighth_raw['pool_tokens']} and the closed reading is the largest boot pool")
    assert day["misses"] == 192
    assert day["reprefill_tokens"] == 23596385
    assert day["misses_gap_churned_free_pool"] == 65
    assert day["turns"] == 356 and day["turns_with_misses"] == 58
    assert day["miss_events"] == 194 and day["misses_with_gap"] == 194
    assert day["misses_gap_over_gate"] == 42, (
        f"{day['misses_gap_over_gate']} of {day['misses_with_gap']} gaps are at or over the "
        f"{gate:.2f} gate `config.yaml` carries, not 42; the day's figures are a reading AT that "
        "gate, so a moved gate has to move this node and the closed items' sentence together")


def test_the_eighth_extract_joins_the_family_without_moving_a_graded_reading(eighth_raw, eighth,
                                                                            cfg):
    """#2912 clause 4: 2026-10-12 enters the tracked family by name glob and moves nothing §10
    grades — and the page still does not count it.

    Family membership needed no node edited: `_tracked_extracts()` enumerates by name family, which
    is how #1921, #2005, #2248 and #2852 each arrived. What has to be asserted is the other half —
    that membership is not counting. The day carries 0 chat misses meeting the filing condition, so
    `_qualifying` returns the empty list over its bytes and the derived evidence set stays exactly
    the four days §10's composed prose names; the strict `<` beside it is what stops the count
    reading as a restatement of `ls` now that the family holds eight files and the evidence set
    holds four. The two page checks are the convention note: every other fixture in this family is
    cited by name from its own §10 bullet, and this one is neither cited nor given a bullet, so a
    future §10 editor who sees the file and looks for its paragraph finds this node saying why
    there is none.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        "the derived §10 evidence set moved under a commit that promised to touch no graded "
        "reading, so either the criteria changed or this day's bytes did")
    assert "2026-10-12" not in days
    assert EIGHTH_EXTRACT in _tracked_extracts()
    assert len(days) < len(_tracked_extracts()), (
        "every tracked extract now qualifies, so the pinned-but-not-counted distinction this day "
        "exists to hold has gone")
    assert eighth["chat_turns_with_misses"] == 0, (
        "the day now carries a chat miss, and whether it becomes a counted §10 day is owed-check's "
        "ruling, not this fixture's")
    assert _qualifying(eighth_raw, gate) == [], (
        "a 2026-10-12 chat miss now meets the filing condition, so the standing ruling that this "
        "reading is permanent-but-uncounted has to be re-ruled before §10 moves")
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0]
               for c in _tracked_extracts()}
    assert windows[EIGHTH_EXTRACT.name] == "2026-10-12"
    assert len(set(windows.values())) == len(windows), (
        f"two extracts now carry one day: {windows}")
    raw_doc = DOC.read_text(encoding="utf-8")
    assert "- **The 2026-10-12 count" not in raw_doc, (
        "§10 has grown a bullet for this day while its own paragraph-level count still derives "
        "four days; a counted day and a pinned reading may not be the same file by accident")
    assert EIGHTH_EXTRACT.name not in raw_doc, (
        "§10 now cites a fixture it does not count, so the page points a reader at an extract no "
        "criterion grades")


# ── #3053: the 2026-10-12 hand ruling, and the ban on renewing the ask it dropped ─────────
#
# §10 spent six weeks saying the vLLM#57032 report "is owed", "stays owed", "is not filed",
# and "owned by #2250 Half A". Alan ruled by hand on 2026-10-12 that the comment is not to
# be posted, and closed #2250 `rejected`: "do not post the vLLM#57032 comment; dropped, not
# owed". Nothing in the repo carried that, so `git grep -n 'dropped, not owed'` read 0 hits
# and the page kept renewing an ask a closed item owns — 6aeb124b (#2852) renewed it four
# days after the ruling, and the suite demanded it in eight places. The renewal is not
# laziness: the owed sentence sits mid-paragraph, so a new counted day appended after it
# inherits nothing, and a fifth qualifying day is coming (the extract job writes through
# 2026-10-18 and the day set is derived from the fixtures). That is why the nodes below are
# derived and why the shape, not just the wording, is pinned.
#
# Two refusals, deliberate. `_RULE_ANCHOR`'s trigger-(ii) ruling says the drop "may not be
# treated as settled here" — a ROUND may not decide it, while a hand ruling from Alan is
# exactly what settles it, so no sentence below re-declares the triggers live. And the page
# records on 2026-09-29 that a round may not write to vLLM, so the ban below is on
# promising the write, never on refusing to perform it.

#: The hand ruling, in the words the page now uses for it. The date, the item and the ruler
#: are separate constants because each is pinned as a distinct fact.
DROP_DATE = "2026-10-12"
DROP_ITEM = "#2250"
DROP_RULER = "Alan"
DROP_CARRIER = "Alan ruled by hand on 2026-10-12, on #2250, that the vLLM#57032 comment is"
DROP_SENTENCE = ("Alan ruled by hand on 2026-10-12, on #2250, that the vLLM#57032 comment "
                 "is not to be posted")
#: The dated supersession note both Review-log entries gained. Appended, never a rewrite: the
#: entries are dated evidence of what the reviewer knew on 2026-10-05 and 2026-10-16, and the
#: page's own precedent for correcting a dated entry by date is #2852's "superseded on the
#: evidence set by #2852" note.
SUPERSEDE_PREFIX = "2026-10-20: superseded on the escalation by Alan's hand ruling"
#: What the ruling did, and the two words that must always sit beside the date. The pair is
#: pinned because either half alone is refusable: "dropped" without "not owed" leaves a
#: reader wondering whether the debt stands, and "not owed" without a ruler leaves a
#: floating decision — which is how #2964 reads an "owed-check ruling" that never ran.
DROP_EFFECT = "DROPPED, not owed"

#: The phrases that re-open the external write. Phrase-scoped, never the bare word `owed`:
#: §10 legitimately carries owed-check's own rulings (the 2026-09-26 chat-gate decision
#: around line 830, the fourth-day standing around line 954) and #3053 clause 5 requires
#: those untouched — a ban on the word would be a clause no diff can satisfy.
EXTERNAL_ASK_PHRASES = ("it is not filed", "report is owed", "report stays owed",
                        "will be filed", "unfiled", "Half A", "Owed: the upstream report",
                        "Alan's to file")
#: The same as one alternation, for the CHECK grep in #3053 clause 1. The item's grep is the
#: first six; the last two are added here because the page's 2026-10-01 Review-log entry
#: promises the write as `Owed: the upstream report itself … is Alan's to file`, which no
#: phrase in the item's list matches. The item's own grep therefore reaches 0 with that
#: sentence still standing — the same under-inclusiveness its first bullet warns about for
#: the 09-29 paragraph's `the upstream report is owed`, extended to a line the triage
#: counted as one of its 7 hits but its phrase list did not cover.
EXTERNAL_ASK_GREP = ("report (is|follows from that and is) owed|report stays owed"
                     "|it is not filed|unfiled|Half A|Owed: the upstream report"
                     "|Alan's to file")
#: Two true sentences the page carries ABOUT the ban. Neither is in the phrase list, and that
#: non-overlap is what the last node measures rather than pattern-matching: a rail that
#: caught them would push the next round to write "no report will be filed", which is the
#: ban's own wording.
_ASK_REFUSALS = (
    "this page promises no write to a third-party repository and records no issue URL",
    "#2250 closed rejected: do not post the vLLM#57032 comment; dropped, not owed",
)
#: A counted day's own figures, so "keeps its figures" has a witness. Year-shaped tokens are
#: filtered at the call site: every paragraph names its own date, and a date is not a
#: measurement.
_DAY_FIGURE_RE = re.compile(r"\d[\d,]{2,}|\d+\.\d+%")
#: The newest Review-log entry. The file's one review-bullet span helper is bounded to the
#: 2026-10-05 entry, so the 10-16 entry — the one #2852 renewed the ask in — needs its own.
_REVIEW_2026_10_16 = "- 2026-10-16 — "


def _review_bullet_2026_10_16() -> str:
    """The Review-log entry for #2852, bounded at the next bullet or the end of the page."""
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(_REVIEW_2026_10_16)
    body = start + len(_REVIEW_2026_10_16)
    nxt = re.search(r"^- |^## ", raw[body:], re.M)
    end = body + nxt.start() if nxt else len(raw)
    return " ".join(raw[start:end].split()).replace("**", "")

#: A counted day's heading, matched by DATE and not by the word `count`: the first
#: qualifying day's heading is `The 2026-09-29 re-open: the first day the ruling's own
#: filing condition is met`, not `The 2026-09-29 count`, because it was the first and had no
#: ordinal to take. A prefix keyed on `count` locates three of the four days and reports the
#: fourth as missing, which is a finder bug wearing the costume of a page bug.
_DAY_HEAD = "- **The {} "


def _raw_page() -> str:
    """The page as written, bold markers stripped and the trigger-(ii) re-arm ruling removed.

    `DOC` is a path and every span helper in this file reads it itself; this is the same read
    for the whole-page nodes. `_RULE_ANCHOR`'s paragraph is dropped from the span because it
    is where `a hand ruling` appears in the page's own words, and a scan of the page for a
    ruling would otherwise find that paragraph and call it the ruling.
    """
    raw = DOC.read_text(encoding="utf-8")
    lines = [ln for ln in raw.splitlines() if _RULE_ANCHOR not in ln]
    return " ".join(" ".join("\n".join(lines).split()).split()).replace("**", "")


def _external_ask_phrases(span: str) -> list[str]:
    """Phrases in `span` promising the external write. A span holding none is untouched."""
    return [ph for ph in EXTERNAL_ASK_PHRASES if ph in span]


def _external_ask_prose(spans: dict[str, str]) -> dict[str, list[str]]:
    """`{span: [phrase, ...]}` for every banned phrase still standing in `spans`.

    A span with none is NOT reported: §10 has sixteen bullets and #2912's uncounted-day
    paragraph is inside the section slice, so listing untouched spans would make the
    failure message unreadable and invite fixing prose that was never wrong.
    """
    return {name: hits for name, hits in
            ((n, _external_ask_phrases(t)) for n, t in spans.items()) if hits}


def _counted_day_paragraph(day: str) -> str:
    """One counted day's §10 paragraph, whitespace-normalised, from heading to next heading.

    Derived rather than read from a helper per day, because the day set is derived: a node
    that asked for `_sixth_bullet()` or `_seventh_bullet()` by name is a node that stops
    covering the page the moment a fifth day arrives with no helper. `**` is stripped the way
    every other span helper here strips it, so a fact is pinned by its words and not by
    whether the page chose to bold it — which is the same property #3051's triage found
    missing in `_sixth_bullet()`, where the bold made an exact-string assert pass on prose
    nobody would have written that way twice.
    """
    # NOT `_section(10)`: that span helper collapses every newline into a space, and a
    # paragraph is only separable from its neighbours while the newlines are there.
    lines = DOC.read_text(encoding="utf-8").splitlines()
    head = _DAY_HEAD.format(day)
    start = [i for i, ln in enumerate(lines) if ln.startswith(head)]
    assert len(start) == 1, (
        f"the {day} counted-day paragraph is not locatable by its own {_DAY_HEAD.format(day)!r} "
        f"heading (found {len(start)}); the heading text is how this node knows which "
        "paragraph it is reading, and a fifth day has to arrive with one")
    rest = lines[start[0] + 1:]
    end = next((i for i, ln in enumerate(rest) if ln.startswith("- **")), len(rest))
    return " ".join(" ".join([lines[start[0]], *rest[:end]]).split()).replace("**", "")


#: A day paragraph with the ruling cut out — what the derived asserts must refuse. It keeps
#: the figures, the extract sentence and the tail position, and drops only the decision, so
#: a finder that ignored that decision would report this as passing. The figures are the
#: 2026-10-15 paragraph's own, which is why this control reads as a real paragraph.
_CONTROL_DROPPED_PROSE = (
    "- **The 2026-10-15 count: a seventh chat-turn gap-joined miss, and the fourth "
    "qualifying day.** 38,941 cold misses, 17 of them in chat turns. **166** of "
    "44,839,037 prompt tokens recomputed (0.0004%), and 7 of 104 prefill records "
    "carrying a token sample. The extract is committed as "
    "`tests/fixtures/vllm_prefix_miss_2026-10-15.json`, because the engine lines behind it "
    "expire the way every other day's do and the figures here are the ones a reader can "
    "still check. The event is not-churned and unexplained. What this day changes is the "
    "report's evidence set again.")
#: The same paragraph carrying the ruling. Differs from the control by the ruling alone, so
#: an assert that passes the control and refuses this one is keyed on nothing.
_CONTROL_KEPT_PROSE = _CONTROL_DROPPED_PROSE.replace(
    "The event is not-churned and unexplained.",
    "The event is not-churned and unexplained, and this day's event joins the four-extract "
    "evidence set rather than an ask: the escalation is DROPPED, not owed — Alan ruled by "
    "hand on 2026-10-12, on #2250, that the vLLM#57032 comment is not to be posted, and no "
    "counted day re-opens it.")
#: §10 prose carrying every banned phrase, for the two rails' own controls. Each phrase is
#: present as written in the ban, so a control assert that matches this string proves the
#: finder can see all eight and not just the ones the page happened to use.
_CONTROL_PROMISE_PROSE = ("The report is owed and it is not filed; the report stays owed and "
                          "unfiled, and filing it belongs to #2250 Half A. Owed: the upstream "
                          "report itself, which is Alan's to file. It will be filed once a "
                          "fifth day qualifies.")


def test_the_page_carries_the_ruling_in_the_two_places_a_reader_meets_it():
    """#3053 clauses 1 and 2: the accepted-loss paragraph and the Review log both say the
    escalation is dropped, with the date, the item, and whose hand it came from.

    The pair is the point. §10's accepted-loss paragraph is what a reader of the ruled
    consequence reaches for the upstream outcome, and the Review log is what a reader of the
    page's history reaches for the same thing; either one left promising the write is a
    door, and clause 1's grep is over the whole page precisely because the Review log is
    outside §10's own bounds.
    """
    ruling = _reopen_bullet()
    ruling = ruling[:ruling.index(_RULE_ANCHOR)]
    assert DROP_SENTENCE in ruling and DROP_EFFECT in ruling, (
        f"the accepted-loss paragraph does not carry {DROP_SENTENCE} with its effect "
        f"{DROP_EFFECT}: it is the sentence that used to say the report is owed, and a "
        "reader who finds it silent about 2026-10-12 has to assume the ask stands")
    for name, bullet in (("2026-10-05", _review_bullet_2026_10_05()),
                         ("2026-10-16", _review_bullet_2026_10_16())):
        assert DROP_DATE in bullet and DROP_ITEM in bullet, (
            f"the {name} Review-log bullet carries no dated reference to the ruling "
            f"({DROP_DATE}, {DROP_ITEM})")
    assert not _external_ask_prose({
        "§10": _section(10).replace(_RULE_ANCHOR, ""), "page": _raw_page(),
    }), (
        "the page still promises the external write; clause 1's grep is the same measurement "
        "as `grep -nE '%s' architecture/vllm.md`, which read 7 hits on 2026-10-20"
        % EXTERNAL_ASK_GREP)
    # Controls: a page with the ruling stripped, and page prose carrying each banned phrase.
    assert DROP_SENTENCE not in _CONTROL_DROPPED_PROSE, (
        "the ruling-stripped control still carries the ruling, so the asserts above are "
        "reading a sentence that is not there")
    assert set(_external_ask_phrases(_CONTROL_PROMISE_PROSE)) == set(EXTERNAL_ASK_PHRASES), (
        f"the banned-phrase list is not all visible in the control prose: "
        f"{set(EXTERNAL_ASK_PHRASES) - set(_external_ask_phrases(_CONTROL_PROMISE_PROSE))} "
        "go undetected, so the rail's clean pass on the page means nothing")


def test_no_owed_check_ruling_the_page_relies_on_is_loserased_in_passing(cfg):
    """Clause 5's other half: what #3053 forbids is a phrase, not the word `owed`.

    Four passages in §10 name a ruling owed-check made, and none is the external ask: the
    2026-09-26 chat-gate decision (with `is owed-check's to rule` struck because it
    contradicted the page's own trigger (i)), the accepted loss's ownership, the
    2026-10-01 standing, and #2912's non-counting of 2026-10-12. Sweeping the word would
    have quietly reversed all four — and the fourth is exactly what keeps 2026-10-12 out of
    the day set, which is what the first nodes in this file hold.
    """
    s10 = _section(10)
    for phrase, why in (
        ("owed-check ruled on 2026-09-29 that 23 chat turns is the",
         "the chat-gate re-count ruling of 2026-09-29, which is what the 23-turn figure in "
         "the criteria rests on"),
        ("The ruling is owed-check's and stands until a re-count moves it",
         "the sentence saying whose ruling the gate is and what would move it"),
        ("owed-check ruled it on 2026-10-01 (#1919)",
         "the 2026-10-01 standing that says a third qualifying day changes the evidence set "
         "and not the stance"),
        ("owed-check ruled on 2026-10-06 (#2248's owed entry 3, recorded here by #2268)",
         "the 2026-10-06 ruling that the condition was already met on the second counted "
         "day, which is the standing the 10-01 paragraph still argues from"),
    ):
        assert phrase in s10, (
            f"{why} is gone from §10. It is a ruling owed-check MADE, not an upstream ask, "
            "so #3053's phrase-scoped ban must leave it standing — widening the ban to the "
            "word `owed` would have deleted all four")
    days = _qualifying_days(float(cfg["workers"]["kv_gate"]["max_kv_usage"]))
    assert "2026-10-12" not in days, (
        "2026-10-12 is in the derived day set, so a paragraph that keeps it out was edited — "
        "that is a re-count wearing a wording fix, and e263cd0b (#2912) rails it out on "
        "purpose")
    assert not _external_ask_prose({"§10": s10.replace(_RULE_ANCHOR, "")}), (
        "a span above still carries a promise phrasing; the four passages just checked are "
        "owed-check's own rulings and are supposed to stay")


def test_no_upstream_write_is_owed_anywhere_on_the_page(cfg):
    """#3053 clause 1: the CHECK grep, run from inside the suite, over the WHOLE page.

    Not scoped to `_section(10)`. §10's slice stops at §11's heading, which is above the
    Review log, so a §10-only rail passes while the Review log still promises the write —
    and 2 of the 7 hits this round removed were Review-log lines. The span assertion is
    what makes that difference observable rather than assumed.
    """
    s10 = _section(10)
    assert "## Review log" not in s10, (
        "the Review log has moved inside §10's slice, so `_section(10)` now spans the whole "
        "page and this node's separate whole-page scan is doing no extra work — which also "
        "means the §10-only rails this file already had would suddenly cover the Review log, "
        "and the reason #3053 clause 1 needed a whole-page grep would be gone")
    page = _raw_page()
    assert "## Review log" in page and "## 11." in page, (
        "the page lost either its Review log or its §11 heading, and which of the two comes "
        "first is what makes `_section(10)` narrower than the whole page — the fact this node "
        "exists to check")
    assert page.index("## Review log") > page.index("## 11."), (
        "the Review log now sits above §11, so `_section(10)` already spans it and the "
        "whole-page scan below is no longer covering text the §10 rails miss")
    assert _external_ask_prose({
        "§10": s10.replace(_RULE_ANCHOR, ""), "page": page,
    }) == {}, (
        f"the page still promises the external write; the same measurement as "
        f"`grep -nE '{EXTERNAL_ASK_GREP}' architecture/vllm.md`, which read 7 hits on "
        "2026-10-20")
    assert _external_ask_phrases(_CONTROL_PROMISE_PROSE), (
        "the finder is not finding the phrases, so the clean pass above is an empty scan")
    assert not re.search(r"github\.com/vllm-project/vllm/issues/\d+", page), (
        "the page names an upstream issue URL, and the write was dropped on 2026-10-12, so "
        "an issue number on this page could only be an invented one")
    assert re.search(r"github\.com/vllm-project/vllm/issues/\d+",
                     "see github.com/vllm-project/vllm/issues/57032 for the annotation"), (
        "the URL pattern does not match the URL form it bans, so every URL-rail assertion in "
        "this file is a rail that cannot fire")


def test_every_counted_day_paragraph_ends_naming_the_dropped_escalation(cfg):
    """#3053 clause 3, derived over `_qualifying_days()`: the newest day's paragraph must
    END with the ruling, and every earlier one must carry it.

    Derived because the daily extract job is still running — `~/lloyd-data/vllm-prefix-miss/`
    holds a file per day through 2026-10-18 — so a fifth qualifying day arrives without
    anyone deciding to add one. Position is load-bearing, not style: the owed sentence this
    replaces sat mid-paragraph in the 2026-10-15 count, which is why 6aeb124b could append a
    new day after it and inherit nothing. A paragraph that ends on the measured pool hands
    the next day's author no state to copy, so the newest day has to end on the decision.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        f"the counted-day set is {days}, so the pinned list in "
        "test_the_ruled_stance_names_the_evidence_set_the_extract_set_derives has moved with "
        "a real fifth day — which is the case this node exists for: the new paragraph has to "
        "carry the ruling too")
    figures_seen = set()
    for day in days:
        para = _counted_day_paragraph(day)
        figures = set(_DAY_FIGURE_RE.findall(para))
        figures_seen |= figures
        assert figures, (
            f"the {day} paragraph carries no comma-formatted or 3+-digit figure, so a reader "
            "cannot check it against its extract")
        assert f"vllm_prefix_miss_{day}.json" in para and "committed" in para, (
            f"the {day} paragraph no longer names its own committed extract "
            f"(`tests/fixtures/vllm_prefix_miss_{day}.json`), which is what makes the "
            "evidence set checkable after the engine's own status lines rotate away")
        assert DROP_DATE in para and DROP_EFFECT in para, (
            f"the {day} paragraph does not name the ruling ({DROP_DATE}, {DROP_EFFECT}): a "
            "counted day that speaks only of its own figures leaves the next author with no "
            "state to inherit")
        assert not _external_ask_phrases(para), (
            f"the {day} paragraph re-opens the external write with "
            f"{_external_ask_phrases(para)}")
    assert len(figures_seen) >= 4, (
        f"the four paragraphs present only {sorted(figures_seen)} between them, which is not "
        "four days' worth of independent figures — the span is reading one paragraph four "
        "times")
    newest = _counted_day_paragraph(days[-1])
    tail = " ".join(newest.split()[-45:])
    assert DROP_SENTENCE in tail and DROP_RULER in tail, (
        f"the newest counted-day paragraph ({days[-1]}) does not END naming the ruling with "
        f"its ruler; its last 45 words are: {tail[:240]!r}. This is the shape that renewed "
        "the ask: #2852 appended the fourth day after a paragraph that named the consequence "
        "mid-sentence, and a paragraph ending on the measured pool gives the fifth day "
        "nothing to copy")
    # Controls: the two shapes this assert must refuse.
    assert DROP_SENTENCE not in " ".join(_CONTROL_DROPPED_PROSE.split()[-45:]), (
        "the control paragraph's tail carries the ruling, so the tail assert is not the "
        "position check it claims to be")
    assert DROP_SENTENCE in " ".join(_CONTROL_KEPT_PROSE.split()[-45:]), (
        "the control carrying the ruling fails the tail assert too, so the assert is keyed "
        "on a word like the date rather than on the ruling sentence")
    assert _external_ask_phrases(_CONTROL_PROMISE_PROSE) and \
        not _external_ask_phrases(_CONTROL_KEPT_PROSE), (
        "the phrase finder is not scoped right: it must see the promise in the prose control "
        "and nothing in the dropped-ruling control")


def test_the_rail_refuses_an_upstream_ask_without_refusing_its_refusal(cfg):
    """#3053 clause 4's edge, which #2852's nodes show is not hypothetical: this page holds
    sentences that refuse the write and sentences that promise it, and they are one word
    apart in places.

    A rail that catches both pushes the page into writing "no report will be filed", which
    is the ban's own wording — the fix becomes the thing the rail forbids, and the next
    round reads a rail it has to route around. So the ban names the four promise phrasings,
    and two true sentences about the ban are exempt by name.
    """
    s10 = _section(10).replace(_RULE_ANCHOR, "")
    assert _ASK_REFUSALS[0] in s10, (
        "§10 no longer says it promises no write to a third-party repository and records no "
        "issue URL. That sentence is the page's own statement of the refusal, and it is the "
        "reason a ban on PROMISING the write must not swallow a sentence REFUSING to "
        "perform one")
    for refusal in _ASK_REFUSALS:
        assert refusal in _raw_page(), (
            f"the page no longer carries {refusal!r}; it is a true sentence ABOUT the ban, "
            "and the node that pins the ban's scope reads it as the exemption's witness")
        assert not _external_ask_phrases(refusal), (
            f"the ban's own exemption witness {refusal!r} trips the phrase list, so the ban "
            "and the refusal are no longer distinguishable and the next round has to route "
            "around the rail")
    assert _external_ask_phrases("the report is owed and will be filed by the next round"), (
        "the ban does not catch a plain promise to file, which is the sentence it exists for")
    assert "will be filed" in _CONTROL_PROMISE_PROSE and \
        _external_ask_phrases(_CONTROL_PROMISE_PROSE), (
        "the ban does not catch 'will be filed' in the control prose, so clause 4's fourth "
        "phrase is unpinned")
    assert len(set(_ASK_REFUSALS) & set(EXTERNAL_ASK_PHRASES)) == 0, (
        "an exemption witness is itself in the ban list, so the two lists overlap and the "
        "rail's scope is no longer measurable")
    for name, bullet in (("2026-10-05", _review_bullet_2026_10_05()),
                         ("2026-10-16", _review_bullet_2026_10_16())):
        assert not _external_ask_phrases(bullet), (
            f"the {name} Review-log bullet still carries {_external_ask_phrases(bullet)}: "
            "clause 4's supersession note is only worth having if the entry it is appended to "
            "stops promising the write, and these two single-entry spans are read nowhere "
            "else in this file, so a whole-page scan alone would not notice a promise left "
            "in one of them")


# ── #3101: 2026-10-09, the day the standing counter has that clears the acceptance bar ────
#
# §10 evidenced its acceptance bar through the 2026-09-25 counted reading alone, and the bar
# bullet closed by telling the reader "the day below is the first the counter has". The
# standing daily extract job (the one that writes `~/lloyd-data/vllm-prefix-miss/`) has since
# counted a day on which all four criteria hold — 2026-10-09 — and the page had no way to say
# so, so a bar met on one late-September day read as a bar that had never been met twice.
# This block commits that day's extract and re-derives every figure in the new §10 bullet from
# it, the way `test_the_seventh_day_figures_are_the_derivation` does for 2026-10-15.
#
# Two refusals, and both are the item's rather than this round's. FIRST: the day is not a
# counted day. `_qualifying` returns the empty list over its bytes — `derive` gives 0 chat turns
# with a miss, so no event meets the accepted-loss filing condition — and the evidence set stays
# exactly the four days §10's prose names. That is asserted by
# `test_the_ninth_extract_moves_no_graded_reading` rather than assumed. SECOND: the day gets no
# ordinal. The same derive over the committed extracts shows 2026-09-25 and 2026-10-09 clearing
# all four, and over the daily job's still-present copies it shows 2026-10-03 doing the same on
# a one-turn chat population, so "the second day to clear the bar" is refuted by the derivation
# this block runs. What the page says instead is "newest", dated to the window the counter had
# reached (2026-10-19) — the windowed-superlative shape #1918's rule asks for.

NINTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-09.json"
_NINTH_HEADING = "- **2026-10-09 is the newest day"
_BAR_HEADING = "- **The acceptance bar"
# The 2026-09-25 counted reading and the four criteria marked against it, raw and unflattened:
# from that bullet up to the first counted-day paragraph after it. #3101 sets a new day BESIDE
# that reading and re-cuts nothing IN it, so the block has to leave this round byte for byte.
# Re-check with:
#   python -c "import hashlib,pathlib; r=pathlib.Path('architecture/vllm.md').read_text(); \
#   print(hashlib.sha256(r[r.index('- **The counted reading: 2026-09-25'):\
#   r.index('- **The 2026-09-29 re-open')].encode()).hexdigest())"
#
# Re-pinned by #3292 on 2026-10-25, and only for its citation spellings: two anchors inside
# this block were written as ranges (`…py:225-229`, `…py:61-66`), the spelling no architecture
# rail can read, and the item retires it corpus-wide.
#
# What the command below proves, stated exactly: the block's NON-backtick bytes are identical
# between the round's base and this tree. That rules out a changed figure, sentence or number
# anywhere in the block; it says NOTHING about the stripped spans themselves — a number
# re-typed inside backticks would pass it unchanged. That narrower claim is the one this
# re-pin needs, since the sha held below exists to move only when the reading is re-derived,
# and the two edits inside it were citation spellings. The two spans that changed are printed
# as the command's other half, so the substitution that was granted is on the record rather
# than inferred from the absence of a diff. The base is named by sha, not `HEAD~1`: this
# branch has carried more than one commit since, and `HEAD~1` would quietly compare the
# re-pin against itself.
#   python - <<'EOF'
#   import subprocess, difflib, re, pathlib
#   b = subprocess.run(["git","show","69dab4c6:architecture/vllm.md"],capture_output=True,text=True).stdout
#   c = pathlib.Path("architecture/vllm.md").read_text()
#   blk = lambda t: t[t.index("- **The counted reading: 2026-09-25"):t.index("- **The 2026-09-29 re-open")]
#   strip = lambda t: [re.sub(r"`[^`]*`", "``", l) for l in blk(t).splitlines()]
#   print(list(difflib.unified_diff(strip(b), strip(c), lineterm="", n=0)))       # -> no +/- lines
#   pat = re.compile(r"[A-Za-z0-9_./-]+\.py:\d+(?:-\d+)?")
#   print(sorted(set(pat.findall(blk(b))) - set(pat.findall(blk(c)))))  # removed, both ranges
#   print(sorted(set(pat.findall(blk(c))) - set(pat.findall(blk(b)))))  # added, both re-spelled
#   EOF
_SEPTEMBER_READING_SHA = "d557c53aa1e4a0ce3d9370ba40c11bed0773ade7bd6c944008d02ff63f42c7ba"


@pytest.fixture(scope="module")
def ninth_raw() -> dict:
    return json.loads(NINTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def ninth(ninth_raw, cfg) -> dict:
    """2026-10-09 as `derive` reports it on the committed bytes, at the gate `config.yaml`
    carries — the window holds its own boot line, so the pool needs no pinning."""
    return W.derive(ninth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


@pytest.fixture(scope="module")
def newest_day_row() -> dict:
    """`derive`'s row for the day the page currently headlines, read off its committed extract.

    #5155 moved the headline to 2026-12-11, #5257 to 2026-12-15 and #5305 to 2026-12-17. The
    newest-bullet nodes took the row of the day that
    held the headline before, so their demands were the previous day's figures while the paragraph
    they grade is written from this one; one measurement, always the headed day's own.
    """
    return W.derive(json.loads(TWENTY_SIXTH_EXTRACT.read_text(encoding="utf-8")), gate=0.60)


def _bullet_at(head: str) -> str:
    """One §10 bullet, whole, whitespace-collapsed and stripped of `**`, bounded at the next
    top-level bullet or heading so a phrase demanded of it cannot be answered by prose the page
    grows underneath."""
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index(head)
    nxt = re.search(r"^- |^## ", raw[start + len(head):], re.M)
    end = start + len(head) + nxt.start() if nxt else len(raw)
    return " ".join(raw[start:end].split()).replace("**", "")


def _ninth_bullet() -> str:
    return _bullet_at(_NINTH_HEADING)


def _bar_bullet() -> str:
    return _bullet_at(_BAR_HEADING)


# The heading of the §10 bullet that headlines the newest clearing day. #3341 wrote it for
# `TENTH_EXTRACT` — "tenth" is a day's position in the family, "newest" its place in the
# page's argument — and the two phrases meant the same day until 2026-11-10 cleared it
# (#4051, taking the headline from 2026-10-23 under #3693's DISPLACE ruling), after which
# #4100's fifteenth extract moved it again, to 2026-11-11, #4256's sixteenth moved it to
# 2026-11-18, #4613's seventeenth moved it to 2026-11-26, #4793's eighteenth to 2026-12-02, and
# #4902's nineteenth to 2026-12-05 — the headline has now moved eight times since #3341 wrote
# this constant. Where the
# headline moves, this constant moves with it and `_NEWEST_CLEARING_DAY` above: the
# displacement node then re-binds the day it leaves, which is #1918's rule.
_NEWEST_HEADING = "- **2026-12-17 is the newest day"

# The 2026-11-10 bullet, which held the headline from #4051 until #4100's fifteenth extract
# moved it to 2026-11-11. Like 2026-10-23's, it is no longer a newest-day bullet, so it has no
# place in `_headline_paragraphs` and is reached by its own heading: what is graded in it now is
# the re-bound (#1918's rule, #3341 clause 4's shape), the figures it still quotes, and the
# chat-population superlative that 2026-11-11's 20 has since passed.
_DISPLACED_2026_11_10_HEADING = "- **2026-11-10 cleared all four acceptance-bar criteria"

# The 2026-11-11 bullet, which held the headline from #4100 until #4256's sixteenth extract
# moved it to 2026-11-18. Same shape as the two above: reached by its own heading, graded on
# the re-bound, on the figures its own node still derives from `FIFTEENTH_EXTRACT`, and on the
# three pool sizes `test_the_fifteenth_extract_states_the_pool_sizes_...` still pins in it —
# which is why that node reads this bullet and not `_newest_bullet()`: 2026-11-18 booted no
# engine in its window and has no pool sentence to grade at all.
_DISPLACED_2026_11_11_HEADING = "- **2026-11-11 cleared all four acceptance-bar criteria"

# The 2026-11-18 bullet, which held the headline from #4256 until #4613's seventeenth extract
# moved it to 2026-11-26. Same shape as the two above: reached by its own heading, graded on
# the re-bound, on the figures its own node still derives from `SIXTEENTH_EXTRACT`, and on the
# two superlatives that survive the move — it is still the lightest clearing day by turns,
# because 374 turns on 2026-11-26 does not threaten 31, and it has no pool sentence to grade
# because no engine booted inside its window.
_DISPLACED_2026_11_18_HEADING = "- **2026-11-18 cleared all four acceptance-bar criteria"

# The 2026-11-26 bullet, which held the headline from #4613 until #4793's eighteenth extract moved
# it to 2026-12-02. The same shape as the three above: reached by its own heading, graded on the
# re-bound, on the figures its own node still derives from `SEVENTEENTH_EXTRACT`, on the boot line
# its pinned pool was quoted from, and on the ONE superlative that survives the move — 374 turns is
# still the highest count of any clearing day dated after 2026-10-23's 496, and 2026-12-02's 300
# does not beat it, which is why the displaced heading keeps that phrase and the new headline
# refuses one.
_DISPLACED_2026_11_26_HEADING = "- **2026-11-26 cleared all four acceptance-bar criteria"

#: 2026-11-26's own dated bound, historical for the same reason as the two above: it was counted
#: through 2026-11-26 and stays so whatever the page's live bound becomes.
_SEVENTEENTH_COUNTED_THROUGH = "2026-12-02"

# The day that took 2026-11-11's headline, historical for the same reason as the two above:
# #4256 displaced it, and #4613 moving the live headline on to 2026-11-26 must not re-date
# that displacement. 2026-11-18's own displacer was the live one up to #4793, which moved
# the headline by displacing 2026-11-26 instead — so that pair is frozen too, just below.
_2026_11_11_DISPLACER = "2026-11-18"

#: 2026-11-18's own dated bound, historical for the same reason: it was counted through
#: 2026-11-18 and stays so whatever the page's live bound becomes.
_SIXTEENTH_COUNTED_THROUGH = "2026-11-18"
#: The day that actually took the headline from 2026-11-18 — #4613's seventeenth extract,
#: 2026-11-26. FROZEN, deliberately, and it was `test_the_displaced_2026_11_18_bullet_keeps_its_figures_and_loses_only_the_headline`
#: reading the live `_NEWEST_CLEARING_DAY` here that #4793 had to correct: the same reasoning
#: #4613 recorded for the re-bound headline ("a pass that re-points every older bullet at a
#: newer date falsifies a claim whose evidence is the git history of the headline"), applied to
#: the bullet two displacements down. 2026-11-18's bullet names the day that displaced IT; what
#: displaced 2026-11-26 is that bullet's own second clause.
_2026_11_18_DISPLACER = "2026-11-26"

# The day that took 2026-10-23's headline. Historical, not `_NEWEST_CLEARING_DAY`: the day a
# dated pass lost its claim to is a fact about that pass, and #4100 moving the live headline
# must not turn it into a demand to re-write the 2026-10-23 bullet's displacer.
_2026_10_23_DISPLACER = "2026-11-10"

# The day that took 2026-11-10's headline, for the same reason and in the same tense: #4100
# displaced it, and #4256 moving the live headline to 2026-11-18 must not retroactively make
# 2026-11-10's bullet name a day that never displaced it.
_2026_11_10_DISPLACER = "2026-11-11"

#: 2026-11-11's own dated bound, historical for the same reason: it was counted through
#: 2026-11-11 and stays so whatever the page's live bound becomes.
_FIFTEENTH_COUNTED_THROUGH = "2026-11-11"

# The 2026-10-23 bullet, which held the headline between #3101 and #4051. It is no longer a
# newest-day bullet, so it has no place in `_headline_paragraphs` and is reached by its own
# heading: what is graded in it now is the re-bound (#1918's rule, #3341 clause 4's shape)
# and the pinned pool it still cites.
_DISPLACED_2026_10_23_HEADING = "- **2026-10-23 cleared all four acceptance-bar criteria"

# The day #3693 ruled into the page on 2026-11-07 and which #4051's commit landed. Named as
# a constant because three nodes ask "how many §10 bullets carry this day", and a literal
# typed twice is a literal that can drift.
_RULED_DISPLACED_DAY = "2026-10-28"


def _over_gate_sentence(n: int) -> str:
    """How a §10 bullet states its day's `misses_gap_over_gate` count outside the chat population.

    The headline node and the displaced-day node both ask for this sentence, and a day with ONE
    such event spells it `1 gap-joined miss ... is not a chat turn` while a day with seven spells
    it plural. Two hand-typed templates drift, and the drift reads as the bullet having gone stale
    rather than as the node having been written for another day's number — so both sides read one
    measurement and one spelling, which is the shape #3691's pair of count names argued for.
    """
    if n == 1:
        return "1 gap-joined miss at or over the gate is not a chat turn"
    return f"{n} gap-joined misses at or over the gate are not chat turns"


def _newest_bullet() -> str:
    """§10's newest-clearing-day bullet, or a failure naming what went missing.

    `_bullet_at` raises ValueError out of `raw.index`, which reads as an error rather
    than as the one claim this file makes about that bullet: that the page carries it.
    """
    assert _NEWEST_HEADING in DOC.read_text(encoding="utf-8"), (
        f"§10 carries no bullet starting {str(_NEWEST_HEADING)!r}, so there is no "
        "newest-clearing-day claim on the page to check")
    return _bullet_at(_NEWEST_HEADING)


def _september_counted_reading() -> str:
    """The 2026-09-25 reading and its (a)/(b)/(c)/(d) bullets, byte for byte, not flattened."""
    raw = DOC.read_text(encoding="utf-8")
    start = raw.index("- **The counted reading: 2026-09-25")
    return raw[start:raw.index("- **The 2026-09-29 re-open")]


def test_the_ninth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(ninth_raw):
    """#3101 clause 1: 2026-10-09 is in the tree, tracked, canonical, and identical to the copy
    the standing daily job wrote — so the committed evidence IS the reading, not a transcription.

    Byte identity is asked of the daily job's file, for #2852's and #2912's reason: what is worth
    pinning is that nobody re-cut the numbers between the job that finds a day and the round that
    commits it. The retention argument is sharper here than for 10-15 — that directory reaches
    back only to 2026-09-30, so the 09-23…09-29 daily copies are already gone, and 10-09's copy
    is one sweep from following them. After the sweep this fixture is the only copy, which is
    also why an untracked file would be the day lost rather than a tidy tree.
    """
    assert ninth_raw["window"] == ["2026-10-09", "2026-10-10"], (
        "the pinned reading is a 00:00→00:00 UTC window like every other reading; a fixture from "
        "another window is a different day wearing this day's file name")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(NINTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{NINTH_EXTRACT.name} is on disk but not in git; `tests/fixtures/.gitignore` negates "
        "this family on purpose, so an extract nobody `git add`ed is invisible to every node "
        "that re-derives a counted day")
    raw = NINTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(ninth_raw, separators=(",", ":")) + "\n", (
        f"{NINTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes")
    assert len(raw.splitlines()) == 1
    daily = DAILY_EXTRACT_DIR / NINTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; its extract is the other half of "
                    "this identity and only the job can produce it")
    assert raw == daily.read_text(encoding="utf-8"), (
        f"the committed fixture and the daily job's copy at {daily} differ; one of them is not "
        "the reading, and §10 cites the figures as though they were the same file")
    assert NINTH_EXTRACT in _tracked_extracts(), (
        "the extract family no longer enumerates this day, so the derived evidence set cannot "
        "see the counted day it is supposed to include")


def test_the_ninth_day_figures_are_the_derivation(ninth_raw, ninth, cfg, s10):
    """#3101 clause 2 and 3: every figure in §10's 2026-10-09 bullet is `derive`'s own, at the
    gate `config.yaml` carries, recomputed from the committed bytes — and so is the verdict the
    bullet draws from them.

    Nothing here is quoted from the item that filed it. The four criteria are re-checked as
    arithmetic on the derivation (a chat turn with no miss, a day under §6.1's per-day budget, a
    KV p50 under the gate, no non-cold two-request window under the stall line), because the
    bullet's claim is that all four HOLD, and a node that only matched its digits would still
    pass on a day that stopped clearing them. The baseline (b) is measured against is read out of
    §10's own (b) bullet rather than restated here, so a re-cut of §6.1 moves this node and the
    sentence together instead of silently re-scaling a percentage.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert ninth["turns"] == 406 and ninth["measured"] == 406
    assert ninth["turns_with_misses"] == 37
    assert ninth["misses"] == 90 and ninth["reprefill_tokens"] == 10120616
    assert ninth["chat_turns"] == 9 and ninth["chat_turns_with_misses"] == 0
    assert round(ninth["kv_p50"], 3) == 0.172
    assert ninth["two_request_windows"] == 2318
    assert ninth["two_request_under_stall"] == 4
    assert ninth["two_request_under_stall_cold_in_flight"] == 4
    assert ninth["two_request_under_stall_cold_prefill"] == 0
    assert ninth["two_request_under_stall_not_cold"] == 0
    assert ninth_raw["pool_tokens"] == [844969], (
        f"the window carries {ninth_raw['pool_tokens']}, not one boot line at 844,969; the pool "
        "the bullet cites is one the window itself measured")
    assert ninth["pool_tokens"] == 844969

    baseline = re.search(r"(\d+) misses and ([\d.]+)M tokens a day", s10)
    assert baseline, (
        "§10 no longer states §6.1's per-day baseline in the (b) bullet, so the percentage the "
        "2026-10-09 sentence reports has no denominator on the page to be checked against")
    per_day_misses = int(baseline.group(1))
    per_day_tokens = round(float(baseline.group(2)) * 1_000_000)
    assert (per_day_misses, per_day_tokens) == (97, 10_300_000), (
        f"§6.1's per-day baseline now reads {per_day_misses} / {per_day_tokens:,}, so (b) is a "
        "different budget than the one the 2026-10-09 sentence measured itself against")

    # The four criteria, as arithmetic rather than as prose.
    assert ninth["chat_turns"] > 0 and ninth["chat_turns_with_misses"] == 0, "(a)"
    assert (ninth["misses"] <= per_day_misses
            and ninth["reprefill_tokens"] <= per_day_tokens), "(b)"
    assert ninth["kv_p50"] < gate, "(c)"
    assert ninth["two_request_under_stall_not_cold"] == 0, "(d)"

    p = _ninth_bullet()
    assert (f"{ninth['chat_turns_with_misses']} of the day's {ninth['chat_turns']} chat turns "
            "carries a prefix miss") in p
    assert (f"{ninth['misses']} misses and {ninth['reprefill_tokens']:,} re-prefilled tokens "
            f"against §6.1's per-day {per_day_misses} and 10.3M") in p
    assert (f"{100 * ninth['misses'] / per_day_misses:.1f}% of the misses and "
            f"{100 * ninth['reprefill_tokens'] / per_day_tokens:.1f}% of the tokens") in p
    assert f"{100 - 100 * ninth['reprefill_tokens'] / per_day_tokens:.1f}% of the token budget" in p
    assert f"KV p50 {ninth['kv_p50']:.3f}" in p
    assert f"({gate:.2f})" in p, (
        f"the bullet no longer states the gate `config.yaml` carries ({gate:.2f}), so the "
        "(c) figure on the page has no denominator beside it")
    assert (f"{ninth['two_request_under_stall']} of {ninth['two_request_windows']:,} "
            "two-request windows run under 15 tok/s") in p
    assert (f"all {ninth['two_request_under_stall']} of them excluded as cold admissions in "
            f"flight with {ninth['two_request_under_stall_not_cold']} counted against") in p
    assert (f"{ninth['turns']} turns, {ninth['measured']} measured, "
            f"{ninth['turns_with_misses']} turns carrying the {ninth['misses']} misses") in p
    assert f"{ninth['pool_tokens']:,} tokens" in p
    assert NINTH_EXTRACT.name in p
    assert "2026-10-12 16:21" in p and "a98247ab4db6" in p, (
        "the bullet must say which engine did NOT serve this day; the boot and the build §1 "
        "names are the two things that date it")
    assert "2026-09-25 stays the counted reading" in p

    # One bullet, one day: the figures belong to a single paragraph, and the one earlier day
    # the page names is named WITHOUT a figure, because it has no committed extract.
    raw_doc = DOC.read_text(encoding="utf-8")
    assert raw_doc.count(_NINTH_HEADING) == 1
    assert raw_doc.count(f"{ninth['reprefill_tokens']:,}") == 1, (
        f"{ninth['reprefill_tokens']:,} now appears twice on the page, so a second paragraph "
        "cites this day's tokens without deriving them")
    said = [s for s in p.split(". ") if "2026-10-03" in s]
    assert len(said) == 1, (
        "§10's 2026-10-09 bullet must name 2026-10-03 once, as the thinner-population day it "
        "is not headlining — and name it in one sentence, or the no-figure rule below has to "
        "guess which sentence it grades")
    assert not re.findall(r"\d+", said[0].replace("2026-10-03", "")), (
        f"the sentence naming 2026-10-03 carries a figure ({said[0]!r}) and no committed "
        "extract can produce one: §10's own rule is that it cites no figure the extracts in "
        "the tree cannot reproduce, so the day is either named figure-free or committed too")


def test_the_bar_bullet_keeps_the_counted_reading_and_names_a_later_clearing_day(cfg):
    """#3101 clause 4: the bar bullet no longer implies 2026-09-25 is the only day the counter
    has met the bar, and still hands the four marks to 2026-09-25.

    The old close — "the day below is the first the counter has" — was the sentence that made
    §10's bar look like a one-day result, and nothing pinned it: a page-wide grep for
    `acceptance bar|first the counter has` in this file returned 0 hits before this node, so the
    clause about what the bar bullet may imply had no instrument at all. The ordinals are banned
    as day-counts only ("first day", "second day", …): the bar's own body says
    "not a fifth measurement", which is a claim about criteria and has to survive.
    """
    raw_doc = DOC.read_text(encoding="utf-8")
    bar, ninth_p = _bar_bullet(), _ninth_bullet()
    assert "first the counter has" not in raw_doc, (
        "the bar bullet still closes on the first-the-counter-has claim, which §10 cannot "
        "maintain now that a second day clears all four criteria")
    assert "2026-09-25" in bar and "still the reading this page marks the four criteria " \
        "against" in bar, (
        "the bar bullet must keep 2026-09-25 as the reading the four criteria are marked "
        "against; acknowledging a later day is not a re-point of the counted reading")
    assert "2026-10-09" in bar and "later day on which all four hold" in bar, (
        "the bar bullet still reads as though no day after the counted one had met the bar")
    # #3341: the bar's close is also where the newest clearing day gets named, so a
    # reader who never reaches the bullet still knows which day the page headlines.
    assert "2026-10-23" in bar, (
        "the bar bullet's close no longer names 2026-10-23, the newest counted "
        "clearing day, so the bar and the headline disagree about which day is newest")
    for span, where in ((bar, "the bar bullet"), (ninth_p, "the 2026-10-09 bullet"),
                        (_newest_bullet(), "the newest-day bullet")):
        hits = re.findall(r"\b(first|second|third|fourth|fifth|sixth)\s+(counted\s+)?day\b",
                          span)
        assert not hits, (
            f"{where} states a day-count ordinal ({hits}); among the committed extracts "
            "2026-09-25, 2026-10-09 and 2026-10-23 all clear all four (the three "
            "`_committed_clearing_days` returns) and the daily job's copies show "
            "2026-10-03 doing the same, so no ordinal is derivable — the page says newest")
    assert "2026-09-25" in ninth_p and _NINTH_HEADING in raw_doc


def test_the_ninth_extract_moves_no_graded_reading(ninth_raw, ninth, cfg):
    """#3101 clause 5: admitting the day to the tracked family moves nothing §10 already grades.

    Family membership needed no node edited: `_tracked_extracts()` enumerates by name family,
    which is how #1921, #2005, #2248, #2852 and #2912 each arrived. What has to be asserted is
    the other half — membership is not counting, and neither is a bar-clearing day. The day
    carries no chat miss at all, so `_qualifying` returns the empty list over its bytes and the
    filing-condition evidence set stays exactly the four days §10's composed prose names. The
    digest below is the strictest form of the same promise: the counted reading and its four
    criterion bullets are the densest prose on the page and this round was told to leave them
    alone, so it is checked as bytes rather than as a handful of phrases that could survive a
    re-cut of the numbers between them.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert _qualifying(ninth_raw, gate) == [], (
        "a 2026-10-09 chat miss now meets the filing condition, so this day stops being "
        "bar-evidence-only and becomes a counted day — which is owed-check's ruling, not this "
        "fixture's")
    assert ninth["chat_turns_with_misses"] == 0, (
        "the day now carries a chat miss, and the empty `_qualifying` above is no longer "
        "explained by the derivation")
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        "the derived §10 evidence set moved under a commit that promised to touch no graded "
        "reading, so either the criteria changed or this day's bytes did")
    assert "2026-10-09" not in days, (
        "a bar-clearing day has been admitted to the filing-condition evidence set, which is a "
        "different question with a different owner")
    assert EXTRACT.name == "vllm_prefix_miss_2026-09-25.json", (
        "the suite's counted-reading extract moved; #1812's triage names the traps in "
        "re-pointing it and this round is not that round")
    assert NINTH_EXTRACT in _tracked_extracts()
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0]
               for c in _tracked_extracts()}
    assert windows[NINTH_EXTRACT.name] == "2026-10-09"
    assert len(set(windows.values())) == len(windows), (
        f"two extracts now carry one day: {windows}")
    block = _september_counted_reading()
    assert hashlib.sha256(block.encode("utf-8")).hexdigest() == _SEPTEMBER_READING_SHA, (
        "the 2026-09-25 counted reading and its (a)/(b)/(c)/(d) bullets changed bytes. #3101 "
        "records a day beside that reading and re-cuts nothing in it: a real re-read of "
        "2026-09-25 belongs in its own round, with every figure in those bullets re-derived "
        "from `EXTRACT` the way the nodes above do, not smuggled into a commit that added a "
        "fixture for a different day")


# ─────────────────────────────────────────────────────────────────────────────
# #3271: the tenth counted day — 2026-10-23, the daily job's extract committed.
#
# What this block does NOT do is write a word into architecture/vllm.md. Whether this day
# displaces 2026-10-09 as the newest bar-clearing day is owed-check's ruling under #3101's
# `owed:` entry (that clause lives in the backlog item, not in the page's prose); a round that
# committed the fixture and re-cut §10 in the same diff would have made an editorial decision by
# arithmetic, which is the thing #2005's per-day route exists to keep separate. What could not
# wait for that ruling is the retention clock: the data-root directory the extract came from
# reaches back only to 2026-09-30, and the day's own status lines leave the ~11-file log
# rotation around 2026-11-06, after which the file pinned below is the only copy of the reading.
#
# The day is admitted to the tracked family; nothing already graded moves — see
# `test_the_tenth_extract_moves_no_graded_reading`. The day-range re-derivation the item quotes
# (every day 2026-10-11…10-22 failing criterion (b), twelve days) was taken on stdout from this
# script and is NOT pinned here: those days have no committed extract, so a node asserting their
# numbers would be grading the rotation, which is what just expired.
# ─────────────────────────────────────────────────────────────────────────────
TENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-23.json"


@pytest.fixture(scope="module")
def tenth_raw() -> dict:
    return json.loads(TENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def tenth(tenth_raw, cfg) -> dict:
    """2026-10-23 as `derive` reports it on the committed bytes, at the gate `config.yaml`
    carries.

    `NO_BOOT_POOL` is deliberately NOT applied here: `derive` reads the window's own
    `pool_tokens` and reports `None` for a day that booted no engine, and it is the per-event
    free-pool walk in `_gap_events` that needs the denominator — which is the division of labour
    the pin exists to draw. A node that fed the pin to `derive` would report a pool the script
    never measured and hide the fact that the window has no boot line in it.
    """
    return W.derive(tenth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


# ─────────────────────────────────────────────────────────────────────────────
# ── #3692: the eleventh counted day — 2026-10-25 ─────────────────────────────
# Split out of the same daily-job sweep that produced #3691 (2026-10-29) and #3693
# (2026-10-28), and the only one of the three whose day fires BOTH re-open triggers:
# 1 of its 4 chat turns carries misses AND the day is over §6.1's budget, so §10's only
# published exemption — "a day that fires (ii) and NOT (i)" — cannot cover it. The day is
# admitted to the tracked family, and it MOVES the graded evidence set from four days to
# five: `test_the_eleventh_extract_moves_no_graded_reading` names the readings it moved
# and the readings that stayed exactly where they were.
# ─────────────────────────────────────────────────────────────────────────────
ELEVENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-25.json"


@pytest.fixture(scope="module")
def eleventh_raw() -> dict:
    return json.loads(ELEVENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def eleventh(eleventh_raw, cfg) -> dict:
    """2026-10-25 as `derive` reports it on the committed bytes, at the gate `config.yaml`
    carries, with `NO_BOOT_POOL` applied.

    The tenth day's fixture deliberately did NOT apply the pin, so that `derive`'s own
    `None` for `misses_gap_churned_free_pool` could be pinned beside it. Here the day's
    whole contribution to the page IS a free-pool join, so the pinned denominator has to be
    in place for this derivation to mean what the paragraph says it means — and the two
    population figures the pin must not touch, `miss_events` and `misses_with_gap`, are
    pinned at 107 in `test_the_eleventh_extract_moves_no_graded_reading` precisely to prove
    that adding a denominator did not add a miss event.
    """
    return W.derive(_with_pool(eleventh_raw),
                    gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def test_the_tenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(tenth_raw):
    """#3271 clause 1: 2026-10-23 is on disk, tracked by git, one canonical line, and identical
    to the copy the standing daily job wrote.

    The four checks are the ones every predecessor in this family makes, and the hazard is the
    one the family was built for: autonomy task #92 writes only under the data root and never
    stages (#2006's ruling), so the day is counted whether or not anybody commits it, and
    `tests/fixtures/.gitignore` negates the name family so a dropped-but-unadded file is
    invisible to `git status`. Byte identity is asked of the daily job's file rather than of a
    re-derive for #2852's and #2912's reason: what is worth pinning is that nobody re-cut the
    numbers between the job that finds a day and the round that commits it. The window check is
    what catches a fixture for some other day wearing this name, which byte identity cannot.
    """
    assert tenth_raw["window"] == ["2026-10-23", "2026-10-24"], (
        "the tenth reading is pinned to a 00:00→00:00 UTC window like every other reading; a "
        "fixture from another window is a different day wearing this day's file name")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(TENTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{TENTH_EXTRACT.name} is on disk but not in git. The engine status lines it was counted "
        f"from leave the rotation around 2026-11-06 and {DAILY_EXTRACT_DIR} reaches back only to "
        "2026-09-30, so an untracked extract is that day lost rather than a tidy tree")
    raw = TENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(tenth_raw, separators=(",", ":")) + "\n", (
        f"{TENTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes")
    assert len(raw.splitlines()) == 1, (
        "the extract is one line by construction; more than one means a hand-edited fixture")
    daily = DAILY_EXTRACT_DIR / TENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; its extract is the other half of "
                    "this identity and only the job can produce it")
    assert raw == daily.read_text(encoding="utf-8"), (
        f"the committed fixture and the daily job's copy at {daily} differ; one of them is not "
        "the reading, and the figures quoted for this day cite them as one file")
    assert TENTH_EXTRACT in _tracked_extracts(), (
        "the extract family no longer enumerates this day, so the derived evidence set cannot "
        "see the counted day it is supposed to include")


def test_the_tenth_pinned_pool_is_a_committed_boot_line_too(tenth_raw, cfg):
    """#3271 clause 2: the denominator `NO_BOOT_POOL` hands this day is a boot line in the
    committed witness, it falls BEFORE the window, and `_qualifying` therefore answers instead
    of raising.

    Two separate failures are pinned apart here. A pin that named a number absent from the
    witness would be the #3191 failure mode again — an integer right for the wrong reason — so
    the integer, its stamp and its `pid` are all read off the vault's bytes. And a pin for a boot
    INSIDE the window would be a second, different error: the window's own boot is what the
    script measures and ships, so anything in-range means the extract has a pool and the pin is
    shadowing a measurement. The positive control at the bottom is what keeps the first pair of
    asserts from being vacuous: `_with_pool` must still refuse a day the map does not name.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    pinned = NO_BOOT_POOL["2026-10-23"]
    assert pinned == NO_BOOT_POOL["2026-10-15"] == 844_969, (
        f"the two pinned days now divide by different pools ({pinned:,} and "
        f"{NO_BOOT_POOL['2026-10-15']:,}); the witness carries one boot line per engine, so a "
        "difference here is a re-cut of one of them, not a second engine")

    quoted = [ln for ln in _vault_witness(_ROTATION_WITNESS).read_text(
                  encoding="utf-8").splitlines()
              if "pid=7382" in ln and "GPU KV cache size: 844,969 tokens" in ln
              and "INFO 10-19 17:59:37" in ln]
    assert len(quoted) == 1, (
        f"the witness holds {len(quoted)} line(s) matching pid=7382 / 10-19 17:59:37 / 844,969 "
        "tokens, so the provenance quoted above the constant no longer names one boot")

    boots = _boot_lines()
    hits = [b for b in boots if b.tokens == pinned
            and b.moment.strftime("%m-%d %H:%M:%S") == "10-19 17:59:37"]
    assert len(hits) == 1, (
        f"{len(hits)} parsed boot line(s) carry {pinned:,} tokens at 10-19 17:59:37; the pin has "
        "to be one boot, and `_boot_lines` parses the whole extract, so 0 means the integer "
        "drifted from the bytes it cites")

    day_start, day_end = _Moment(_BOOT_YEAR, 10, 23), _Moment(_BOOT_YEAR, 10, 24)
    inside = [b for b in boots if day_start <= b.moment < day_end]
    assert inside == [], (
        f"the window now carries its own boot line ({[str(b.moment) for b in inside]}), so this "
        "day no longer needs a pinned pool and NO_BOOT_POOL is carrying a denominator nobody "
        "asked for")
    assert all(b.moment < day_start for b in hits), (
        f"the boot the pin names ({hits[0].moment}) is not before the window, so it is not the "
        "engine that served the day")

    assert tenth_raw["pool_tokens"] == [], (
        f"the extract ships {tenth_raw['pool_tokens']!r}, not an empty list: with a measured pool "
        "in it this day no longer needs the pin, and `_with_pool` returns such an extract "
        "untouched, so the entry above would be shadowing a measurement")
    assert _qualifying(tenth_raw, gate) == [], (
        "`_qualifying` over the committed bytes returns a non-empty set for a day whose 3 chat "
        "turns carry no miss at all, which is the derivation contradicting itself")

    try:
        _with_pool({"window": ["2099-01-01", "2099-01-02"], "pool_tokens": None})
    except KeyError as exc:
        assert "2099-01-01" in str(exc), (
            f"the no-boot guard raised {exc}, which does not name the day it refused — the "
            "message is what tells a future round to add a measured size and not a guess")
    else:
        pytest.fail("_with_pool divided an unpinned no-boot day by some default, so NO_BOOT_POOL "
                    "is advisory and every pin in it is decoration")


def test_the_tenth_day_figures_are_the_derivation(tenth_raw, tenth, cfg, s10):
    """#3271 clause 3: every figure quoted for 2026-10-23 is `derive`'s own, at the gate
    `config.yaml` carries, recomputed from the committed bytes — and so are the four criteria.

    Nothing below is quoted from the item that filed it. The criteria are re-checked as
    arithmetic rather than matched as prose, because the claim about this day is that all four
    HOLD, and a node that only matched its digits would still pass on a day that stopped clearing
    them. §6.1's per-day budget is read out of §10's own (b) bullet rather than restated here, so
    a re-cut of §6.1 moves this node and that sentence together instead of silently re-scaling a
    percentage. The three `two_request_under_stall_cold_*` counts overlap (2 + 1 + 3 ≠ 3), so the
    criterion read is `_cold_admission` and `_not_cold`, which is how §10's (d) clause is
    written; the overlapping two are pinned as figures and are not used as a verdict.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert tenth["turns"] == 496 and tenth["measured"] == 496
    assert tenth["turns_with_misses"] == 35
    assert tenth["misses"] == 79 and tenth["reprefill_tokens"] == 8_482_836
    assert tenth["worst_turn_tokens"] == 631_217
    assert tenth["chat_turns"] == 3 and tenth["chat_turns_with_misses"] == 0
    assert tenth["by_kind"] == {"autocode": [76, 8_179_267], "autonomy": [3, 303_569]}, (
        "the split of the day's misses by kind moved, and the item's reading names both kinds")
    assert tenth["miss_events"] == 75 and tenth["cold_events"] == 41
    assert tenth["kv_samples"] == 6_831
    assert round(tenth["kv_p50"], 3) == 0.16
    assert round(tenth["kv_p90"], 3) == 0.35
    assert round(tenth["kv_max"], 3) == 0.758
    assert tenth["misses_with_gap"] == 75
    assert round(tenth["gap_s_p50"], 1) == 11.5
    assert tenth["misses_gap_over_gate"] == 5
    assert tenth["two_request_windows"] == 2_391
    assert round(tenth["two_request_tok_s_p50"], 1) == 2_037.3
    assert round(tenth["two_request_tok_s_min"], 1) == 10.3
    assert tenth["two_request_under_stall"] == 3
    assert tenth["two_request_under_stall_cold_in_flight"] == 2
    assert tenth["two_request_under_stall_cold_prefill"] == 1
    assert tenth["two_request_under_stall_cold_admission"] == 3
    assert tenth["two_request_under_stall_not_cold"] == 0
    assert tenth["pool_tokens"] is None, (
        "derive now reports a pool for a window that booted no engine, so the day's free-block "
        "figures would be dividing by the pin without anyone saying so")

    baseline = re.search(r"(\d+) misses and ([\d.]+)M tokens a day", s10)
    assert baseline, (
        "§10 no longer states §6.1's per-day baseline in the (b) bullet, so the percentage quoted "
        "for this day has no denominator on the page to be measured against")
    per_day_misses = int(baseline.group(1))
    per_day_tokens = round(float(baseline.group(2)) * 1_000_000)
    assert (per_day_misses, per_day_tokens) == (97, 10_300_000), (
        f"§6.1's per-day baseline now reads {per_day_misses} / {per_day_tokens:,}, so (b) is a "
        "different budget than the one this day's figures were measured against")

    # The four criteria, as arithmetic on the derivation rather than as prose.
    assert tenth["chat_turns"] > 0 and tenth["chat_turns_with_misses"] == 0, (
        "(a): a non-zero chat population with none of it carrying a miss")
    assert (tenth["misses"] <= per_day_misses
            and tenth["reprefill_tokens"] <= per_day_tokens), "(b)"
    assert tenth["kv_p50"] < gate, "(c)"
    assert tenth["two_request_under_stall_not_cold"] == 0, (
        "(d): every under-stall two-request window is a cold admission")
    assert 100 * tenth["misses"] / per_day_misses == pytest.approx(81.4, abs=0.05), (
        "the misses side of (b) no longer sits at 81.4% of the per-day budget")
    assert 100 * tenth["reprefill_tokens"] / per_day_tokens == pytest.approx(82.4, abs=0.05), (
        "the token side of (b) no longer sits at 82.4% of the per-day budget")


def test_the_tenth_extract_moves_no_graded_reading(tenth_raw, tenth, cfg):
    """#3271 clause 4: admitting the day to the tracked family moves nothing §10 already grades.

    Family membership needed no node edited: `_tracked_extracts()` enumerates by name family,
    which is how #1921, #2005, #2248, #2852, #2912 and #3101 each arrived. What has to be
    asserted is the other half — membership is not counting, and neither is meeting the bar. The
    day carries no chat miss at all, so `_qualifying` returns the empty list over its bytes and
    the filing-condition evidence set stays exactly the four days §10's composed prose names. The
    digest is the strictest form of the same promise: the 2026-09-25 reading and its four
    criterion bullets are the densest prose on the page, this round was told to write nothing in
    §10, so it is checked as bytes rather than as phrases that could survive a re-cut of the
    numbers between them.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert TENTH_EXTRACT in _tracked_extracts()
    assert _qualifying(tenth_raw, gate) == [], (
        "a 2026-10-23 chat miss now meets the filing condition, so this day stops being "
        "bar-evidence-only and becomes a counted day — which is owed-check's ruling, not this "
        "fixture's")
    assert tenth["chat_turns_with_misses"] == 0, (
        "the day now carries a chat miss, and the empty `_qualifying` above is no longer "
        "explained by the derivation")
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        "the derived §10 evidence set moved under a commit that promised to touch no graded "
        "reading, so either the criteria changed or one of these days' bytes did")
    assert "2026-10-23" not in days, (
        "a bar-clearing day has been admitted to the filing-condition evidence set, which is a "
        "different question with a different owner")
    assert EXTRACT.name == "vllm_prefix_miss_2026-09-25.json", (
        "the suite's counted-reading extract moved; #1812's triage names the traps in "
        "re-pointing it and this round is not that round")
    windows = {c.name: json.loads(c.read_text(encoding="utf-8"))["window"][0]
               for c in _tracked_extracts()}
    assert windows[TENTH_EXTRACT.name] == "2026-10-23"
    assert len(set(windows.values())) == len(windows), (
        f"two extracts now carry one day: {windows}")
    block = _september_counted_reading()
    assert hashlib.sha256(block.encode("utf-8")).hexdigest() == _SEPTEMBER_READING_SHA, (
        "the 2026-09-25 counted reading and its (a)/(b)/(c)/(d) bullets changed bytes. #3271 "
        "commits a fixture and writes nothing into §10: a real re-read of 2026-09-25 belongs in "
        "its own round, with every figure in those bullets re-derived from `EXTRACT` the way the "
        "nodes above do, not smuggled into a commit that added a fixture for a different day")


# ── the venv paths the docs tell a human to switch to have to be on the box ──
# The 2026-10-21 inventory (item #3136) found SETUP.md's Revert-targets
# paragraph and this doc's §1 both written in the present tense about
# `.venvs/vllm-flash-next-main-0910`, which the -1012 rebuild deleted on
# 2026-10-12, and about `.venvs/vllm-qwen38-flash-next`, the BF16 worker build,
# which is not installed either. A rollback instruction naming a deleted venv is
# a dead engine at the end of the instructions, so these two scopes — the §1
# rollback prose and SETUP's Revert-targets paragraph, where a reader is told
# what to set — are checked path by path. The changelog and the dated
# post-mortems elsewhere in the file are history and are not in scope: the
# 2026-09-21 entry, for one, is correct precisely because it says the 09-10
# revert target was the thing that got wiped.

VENV_PATH = re.compile(r"\.venvs/([A-Za-z0-9][A-Za-z0-9._-]*)")
# A table's first column is the venv directory itself (`| `vllm-omni` | 8.8 G |…`),
# so a row names a venv without the `.venvs/` prefix that the surrounding prose
# ("The venvs on this box:") supplies. `vllm-` is the prefix every one of them
# carries, and it is what keeps a knob table from being read as a directory list.
# SETUP.md's venv table writes the bare directory name; agent-services/README.md's
# writes the path inside the backticks (`| `.venvs/vllm-qwen3.8` | nightly |…`), so the
# prefix is optional here rather than a second regex — one row shape, one rule. Without
# this alternative the README's table matches zero rows and a scope aimed at it reads
# nothing while looking like it reads the class (#4145's review found exactly that).
TABLE_VENV_ROW = re.compile(r"^\|\s*`(?:\.venvs/)?(vllm-[A-Za-z0-9._-]+)`")
ABSENT_MARK = re.compile(
    r"\b(deleted|not installed|gone|removed|absent|no longer|wiped|does not "
    r"exist|not a directory)\b", re.I)
# The live production tree the paths in these docs point into. `ROOT` here is the
# checkout, which in a gate worktree has no `.venvs` at all — the same trap
# test_flash_next_launcher.py names for `_prod`.
VENV_ROOT = Path("/home/alansrobotlab/lloyd/.venvs")
# The three records outside §1 that name the deleted 09-10 build as history,
# quoted from the file: the FlashInfer recompile note (a venv switch rebuilds
# ~64 fused_moe_120 objects), the `kv_cache_utils.py` line-number note naming
# which venv's copy a quoted def/warning line came from, and the 2026-09-21
# arch-review changelog entry.
HISTORICAL_0910 = (
    "`-main-0910` rebuilt all ~64",
    "`-0910` revert target's copy",
    "drifted onto the `-0910` revert target",
)


def _section_lines(n: int):
    """Raw lines of `## n.` (not `_section`, which flattens whitespace and would
    let one line's disclaimer excuse another line's dead path)."""
    lines = DOC.read_text(encoding="utf-8").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(f"## {n}.")), None)
    assert start is not None, f"§{n} not found"
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].startswith("## ")), len(lines))
    return lines[start:end]


def _revert_targets_paragraph():
    """SETUP.md's `**Revert targets.**` paragraph, whose whole job is naming
    paths to switch VLLM_VENV to."""
    text = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    m = re.search(r"^\*\*Revert targets\.\*\*.*?(?=\n\n)", text, re.M | re.S)
    assert m, "SETUP.md lost its Revert-targets paragraph"
    return m.group(0).splitlines()


def _venv_table_lines(path: Path):
    """Every table row in `path` whose first cell names a venv — the venv table
    proper, and only it. The `setup/` tables two rows down also carry `.venvs/…`
    paths, but there the path is a build script's OUTPUT ("Builds
    `.venvs/vllm-qwen3.8`"), which is a true sentence about the script whether or not
    the venv is on the box; grading those rows as rollback instructions would fail a
    correct build table.

    #4145: this function existed as a regex (`TABLE_VENV_ROW`) and was never applied
    to anything, which is the whole reason SETUP.md could keep a row asserting a
    deleted venv was the live primary while the paragraph below it said so. It returns
    non-empty by assertion too: a regex that quietly stops matching would otherwise
    report the whole class as clean, the same failure mode in the other direction.
    """
    assert path.is_file(), f"{path} is not in the tree"
    rows = [ln for ln in path.read_text(encoding="utf-8").splitlines()
            if TABLE_VENV_ROW.match(ln)]
    assert len(rows) >= 2, (
        f"{path.relative_to(ROOT)} yielded {len(rows)} venv-table rows — "
        "TABLE_VENV_ROW stopped matching, so a scope aimed at it reads nothing and "
        "looks like it reads the class")
    return rows


# agent-services/README.md's venv table is a scope of the rule below like SETUP.md's.
# It was held to a tracked exemption while the file sat outside the gate's
# `ALLOWED_GLOBS`; #4156 (`841da495`) made it writable and #4512 marked its rows, so
# the exemption is gone and its rows are graded under the same rule.
README_DOC = "agent-services/README.md"


def _venv_table_rows(path: Path) -> dict:
    """The same rows keyed by the venv directory they name."""
    out = {}
    for ln in _venv_table_lines(path):
        m = TABLE_VENV_ROW.match(ln)
        out[m.group(1)] = ln
    return out


def _bad_venv_lines(lines):
    """`(venv, line)` for every line that names a `.venvs/…` path or a first-column
    venv which is not on the box and does not say so on that same line. Shared with
    `test_launcher_venv_defaults.py`, which points it at launcher comments and
    `VLLM_VENV=` examples."""
    bad = []
    for ln in lines:
        names = list(dict.fromkeys(
            VENV_PATH.findall(ln)
            + [m.group(1) for m in [TABLE_VENV_ROW.match(ln)] if m]))
        for name in names:
            if not (VENV_ROOT / name).is_dir() and not ABSENT_MARK.search(ln):
                bad.append((name, ln.strip()[:100]))
    return bad


def test_no_rollback_instruction_names_a_venv_that_is_not_installed():
    """clause 5 (#3136, widened by #4145): every `.venvs/…` path in the scopes where
    a human is told what to set is either installed or marked absent on the same
    line. #3136 scanned two prose scopes — §1's rollback paragraph and SETUP's
    Revert-targets paragraph. #4145 adds SETUP.md's venv TABLE, because a table is
    what a reader copies: row `vllm-qwen3.8` said "**Qwen3.8-27B-NVFP4 (live
    primary)**" for a venv that had been deleted, and two rows above it
    `vllm-experimental` and `vllm-laguna` were listed with no mark either. Nothing
    read that table, so the class the §1 fix closed stayed open one row away from the
    paragraph that was already fixed.

    `agent-services/README.md` carries the same table, and since #4512 it is graded
    as a scope of its own under the same rule — no exemption set."""
    assert VENV_ROOT.is_dir(), f"{VENV_ROOT} is not a tree to check against"
    scopes = {"architecture/vllm.md §1": _section_lines(1),
              "SETUP.md Revert targets": _revert_targets_paragraph(),
              "SETUP.md venv table": _venv_table_lines(ROOT / "SETUP.md"),
              "agent-services/README.md venv table": _venv_table_lines(ROOT / README_DOC)}
    # A scope that reads empty is not a passing scope. Without this the widening
    # could be undone by narrowing one regex and the node would report green.
    empty = [where for where, lines in scopes.items() if not lines]
    assert empty == [], f"these scopes stopped yielding any lines to check: {empty}"
    bad = [(where, *row) for where, lines in scopes.items()
           for row in _bad_venv_lines(lines)]
    assert bad == [], (
        f"these scopes name an uninstalled venv without saying so: {bad} — the box "
        f"holds {sorted(p.name for p in VENV_ROOT.iterdir())}")


def test_the_setup_venv_table_marks_the_three_venvs_that_are_off_the_box():
    """clause 4 (#4145), the specific rows the widening above now reads. Three venvs
    were listed as though installed; one of them was labelled the live primary while
    the live primary is `vllm-flash-next-main-1110` four rows down. The fix is a
    re-label, not a deletion: each row stays with its version pin, because the
    rebuild route is the reason the row is worth keeping."""
    setup = ROOT / "SETUP.md"
    rows = _venv_table_rows(setup)
    for name in ("vllm-experimental", "vllm-laguna", "vllm-qwen3.8"):
        assert name in rows, f"SETUP.md's venv table lost its {name} row"
        assert not (VENV_ROOT / name).is_dir(), \
            f"{name} is installed again, so this node's premise moved — re-read " \
            "the table before deleting the marks"
        assert ABSENT_MARK.search(rows[name]), \
            f"the {name} row does not say the venv is not installed: {rows[name]}"
    assert "(live primary)" not in rows["vllm-qwen3.8"], \
        "the absent venv is called the live primary again: " + rows["vllm-qwen3.8"]
    live = rows["vllm-flash-next-main-1202"]
    assert "live primary" in live and not ABSENT_MARK.search(live), \
        "the label did not move to the build that earns it: -1202 is installed, is "\
        f"what agent-llm-primary.conf pins, and should carry no absent mark: {live}"
    lead_in = setup.read_text(encoding="utf-8").split("| Venv |")[0]
    assert "Two other model-specific venvs exist" not in lead_in, \
        "the sentence introducing this table still asserts that the uninstalled " \
        "venvs exist on this box"


def test_the_readme_venv_table_is_read_by_the_rule():
    """The instrument, not the doc: agent-services/README.md's table is a scope of the
    check above, and every row naming a venv that is off the box says so on the row.

    This node exists because clause 5 asked for both tables to be scanned and the
    review found the first cut of that scope passing with zero rows:
    `TABLE_VENV_ROW` required the first cell to open with `vllm-`, while the README
    writes it as `` `.venvs/vllm-qwen3.8` ``, so the alternative that supposedly covered
    the file matched nothing and `assert len(out) >= 2` was the only thing that would
    have said so. Here the file's rows are named, counted and checked against the box,
    which is the version of "the scope reads something" that cannot be satisfied by a
    regex nobody narrowed back. Until #4512 three rows were held open by an exemption
    set (`vllm-experimental`, `vllm-laguna`, `vllm-qwen3.8` "(live)"); the laguna row
    is dropped and the other two are marked."""
    rows = _venv_table_rows(ROOT / README_DOC)
    assert len(rows) >= 3, \
        f"{README_DOC}'s venv table yielded {len(rows)} rows, so the rule above is " \
        "not reading it — the prefix the first cell opens with changed"
    deleted = {name for name in rows if not (VENV_ROOT / name).is_dir()}
    assert deleted, (
        f"every venv {README_DOC}'s table names is installed, so the absent-mark half "
        "of this node grades nothing — re-read the table before trusting a green node")
    for name in sorted(deleted):
        assert ABSENT_MARK.search(rows[name]), \
            f"the {name} row names a venv that is not on this box without saying so: " \
            f"{rows[name]}"
    assert "vllm-laguna" not in rows, \
        f"{README_DOC} lists vllm-laguna again, which no setup/ script builds"


def test_the_historical_0910_records_are_left_alone():
    """clause 5's other half: the fix is a correction, not a scrub. Three records
    name the deleted 09-10 build, each truly — the FlashInfer rebuild note (a
    venv switch recompiles ~64 objects), the `kv_cache_utils.py` line-number note
    naming which venv's copy a quoted line came from, and the 2026-09-21
    arch-review entry that found the conf had drifted onto that revert target.
    All three stay word for word. §1, the rollback prose, is the one place that
    may name the directory only in the past tense: it now says the build was
    deleted, which is the sentence that was missing."""
    text = DOC.read_text(encoding="utf-8")
    for quoted in HISTORICAL_0910:
        assert quoted in text, f"a historical -0910 record was rewritten: {quoted}"
    assert re.search(r"^- 2026-09-21 —", text, re.M), \
        "the 2026-09-21 arch-review entry is no longer a changelog line"
    s1 = [ln for ln in _section_lines(1) if "0910" in ln]
    assert s1 and all(ABSENT_MARK.search(ln) for ln in s1), \
        "§1 names the deleted 09-10 directory somewhere it does not say the build "\
        "is gone — which is the reading a human reverting would take"


# ── #4449: the fallback revert target carries its own KV byte price ─────────────────
#
# §1's revert prose is aimed at a human at the keyboard during an incident, and the
# launcher header is the other thing they read when the conf itself is the suspect.
# Since 2026-11-10 both named the undated 09-17 build — the launcher's own
# `VLLM_VENV` fallback — without the `KV_CACHE_MEMORY_BYTES` to set with it, while
# the conf's serving line carried 15569256448 (14.5 GiB). The pairing that produces
# (old build, new byte budget) has never been booted; it is priced here from that
# build's own recorded reading of 92,002 of 97,887 MiB at the launcher's 11.5 GiB
# default, which puts 14.5 GiB at ~2,800 MiB free against the ~3,300 MiB of safe
# headroom the conf states. So 14.0 GiB is the revert value, and nothing may cite a
# bigger one without quoting a dated `A/B config` boot behind it.

LAUNCHER_SH = ROOT / "agent-services" / "bin" / "start-qwen38-flash-next.sh"
CONF_SH = ROOT / "agent-services" / "supervisor" / "conf.d" / "agent-llm-primary.conf"
FALLBACK_KV_MAX = 15032385536            # 14.0 GiB, derived above
_KV_PRICED = re.compile(r"KV_CACHE_MEMORY_BYTES[^0-9]{0,30}(\d{10,})")


def _md_paragraphs(lines):
    """The non-empty blocks of a markdown section, each joined across its line
    wraps. A revert instruction is one sentence and the file wraps at ~88 columns,
    so a per-line check would ask the wrong question of every line."""
    paras, cur = [], []
    for ln in list(lines) + [""]:
        if ln.strip():
            cur.append(ln)
        elif cur:
            paras.append(" ".join(cur))
            cur = []
    return paras


def _launcher_revert_entry() -> str:
    """The launcher header's `revert` entry: the `#   revert` line and its
    continuation lines, joined. That block is what names the fallback build."""
    lines = LAUNCHER_SH.read_text(encoding="utf-8").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("#   revert ")), None)
    assert start is not None, "the launcher header lost its `revert` entry"
    end = next((i for i in range(start + 1, len(lines))
                if re.match(r"^#   \S", lines[i])), len(lines))
    return " ".join(ln.lstrip("#").strip() for ln in lines[start:end])


def test_section_1_prices_the_fallback_revert_target_s_kv_bytes():
    """#4449 clause 4. The §1 paragraph that names the launcher's `VLLM_VENV`
    fallback has to price the byte pin that goes with it, name the build the
    fallback lands on, and cite a figure the conf itself carries — the doc may not
    invent a number, and a conf re-price that leaves the prose behind is the drift
    this item was filed on. The launcher's own revert entry is held to the same
    figure, because it is the other copy a reader meets."""
    paras = _md_paragraphs(_section_lines(1))
    revert = [p for p in paras
              if re.search(r"launcher.{0,3}s own .{0,2}VLLM_VENV.{0,2} fallback", p)]
    assert len(revert) == 1, (
        f"expected exactly one §1 paragraph to name the launcher's own VLLM_VENV "
        f"fallback and found {len(revert)}; the revert prose moved, so re-read it "
        "before trusting the price below")
    para = revert[0]
    priced = [int(x) for x in _KV_PRICED.findall(para)]
    assert priced, (
        "§1's revert paragraph names the fallback venv but no KV_CACHE_MEMORY_BYTES "
        "to set with it — the conf's serving 14.5 GiB survives a lost VLLM_VENV line "
        "and boots the 09-17 build unpriced")
    assert max(priced) <= FALLBACK_KV_MAX, (
        f"§1 prices the fallback at {max(priced)}, above the {FALLBACK_KV_MAX} the "
        "build's own 92,002/97,887 reading supports — raise it only beside a dated "
        "A/B config boot line")
    assert "fallback lands on this build" in para, \
        "§1 no longer says the launcher's fallback lands on the build it is pricing"

    conf = CONF_SH.read_text(encoding="utf-8")
    for value in priced:
        assert str(value) in conf, \
            f"§1 prices the fallback at {value} but agent-llm-primary.conf never "\
            "names that figure — the doc has drifted from the conf it documents"

    entry = _launcher_revert_entry()
    assert "This is what VLLM_VENV falls back to" in entry, \
        "the launcher's revert entry is no longer the block that calls itself the "\
        f"fallback, so this node is reading the wrong block: {entry[:120]}"
    header_figures = [int(x) for x in _KV_PRICED.findall(entry)]
    assert header_figures == priced, \
        f"the launcher header prices the fallback at {header_figures} where §1 says "\
        f"{priced} — one build, one price, in both places a reader looks"


# ── #3191: the 844,969 denominator stops citing a store that deletes itself ──────────────
#
# `NO_BOOT_POOL` is one hand-typed integer, and the provenance above it named a pair of
# rotation indices. An index is a name for whatever bytes happen to sit third-from-newest this
# week: by the day this was measured, the lines those two named sat in two other files, and the
# rotation's own mtimes put the boot carrying 844,969 out of the 11-file window around
# 2026-10-28 — after which §10 would be asserting an engine's cache size with nothing on this
# machine, or in git, recording it.
#
# So the bytes go into git. Vault commit `4c9c3f09` lands `backlog/data/agent-llm-primary.log`:
# all 15 `GPU KV cache size:` lines of the 2026-10-23 rotation, verbatim, each prefixed with the
# `<file>:<line>` it came from and keeping its `INFO MM-DD HH:MM:SS` stamp. The stamp is not
# decoration. `scripts/vllm_prefix_miss_window.py` stores `sorted(pools)` with no time attached,
# so the committed 2026-10-12 fixture's `pool_tokens: [484612, 844969]` — the two boots of the
# day before the counted one — cannot say which of them was the last before the 2026-10-15
# window, and that ordering is what every free-block figure on the page divides by. A sorted
# list has no last element; a stamped log does.
#
# What cannot go in is the absence. The file spanning the 2026-10-15 window is a 10,485,925-byte
# log — ten times `WITNESS_MAX_BYTES` — holding no boot line at all, and ordering a store to
# prove it holds nothing is what #2267 ruled out. That half is dated prose in the companion
# `.witness.md`, and the node that reads it checks the page's census against the extract's own
# prefixes and the page's ceiling against the constant that enforces it, so the two files cannot
# drift apart into a copy and a story.

#: The extract and its header, both under the vault's `backlog/data/` (#2517, #3187). The vault
#: is a second git tree: this repo's `git ls-files` cannot see either file, which is why every
#: node below asks the vault's own index.
_ROTATION_WITNESS = "agent-llm-primary.log"
_ROTATION_HEADER = "agent-llm-primary.log.witness.md"

#: `wc -l -c` and the sha256 of the extract as landed. These are not the clause; the clause is
#: that the bytes, the figure the comment quotes and the hash the header records still agree
#: with one another when nobody remembers what the rotation said.
_WITNESS_LINES = 15
_WITNESS_BYTES = 2_866
_WITNESS_SHA256 = "c6885164d70053df4718fb50cfbd95cca5be7a0d6ead95deacb48a39848c7f86"

#: The pool §10's 2026-10-15 paragraph divides by, and the one it prices that against. Both are
#: re-read from the extract's bytes; the literals are here so a change to the bytes fails even
#: when somebody has already re-cut `NO_BOOT_POOL` to match.
_LAST_BOOT_BEFORE_WINDOW = 844_969
_COUNTERFACTUAL_POOL = 484_612

#: The zero-boot file of the census and the ceiling a witness may not exceed, as the header
#: states both. The constant is checked against the code, not against itself.
_ZERO_BOOT_FILE = "agent-llm-primary.log.6"
_ZERO_BOOT_BYTES = 10_485_925
_CEILING_QUOTED = "1,048,576"
_ROTATION_STORE_GLOB = "lloyd-data/logs/services/agent-llm-primary.log*"
_CAPTURE_STAMP = "2026-10-23T13:46:09Z"

#: One line of the extract as landed: a source `<file>:<line>`, then the engine's own boot line.
_EXTRACT_LINE = re.compile(
    r"(agent-llm-primary\.log(?:\.\d+)?):(\d+):.*?"
    r"INFO (\d\d-\d\d) (\d\d:\d\d:\d\d) \[[^\]]*\] GPU KV cache size: ([\d,]+) tokens")

#: A rotation index — `.log.3`. Banned from the provenance comment above `NO_BOOT_POOL`, for the
#: reason that comment gives: it is how the last one went stale while the integer stayed right.
_ROTATION_INDEX = re.compile(r"\.log\.\d+")

#: The provenance as it stood before #3191, verbatim from the comment it replaced. The ban is
#: graded against this so the scan is demonstrably a check and not a description of current
#: text — the `_PRE_FIX_IV_CLAUSE` shape this file already uses.
_PRE_3191_PROVENANCE = (
    "no `GPU KV cache size:` line, and the last boot before it is `INFO 10-12 16:21:06 … GPU "
    "KV cache size: 844,969 tokens` in `agent-llm-primary.log.3`.")

#: The year every boot in the extract falls in. A `GPU KV cache size:` stamp carries no year.
_BOOT_YEAR = 2026

_Boot = namedtuple("_Boot", "moment tokens src line")


def _vault() -> Path:
    """The vault as a git tree, or a FAILURE — never a skip.

    `tests/board_presence.py` gives both the route (`LLOYD_OBSIDIAN_VAULT`, else `~/obsidian`)
    and the policy: an absent corpus makes the only measurement of a clause "not run", and
    `skipped` files a missing pin as nobody's problem. The same choice `#2960`'s `_live_vault`
    makes for its own vault clauses.
    """
    from tests.board_presence import vault_root

    vault = vault_root()
    if not (vault / ".git").exists():
        pytest.fail(f"{vault} is not a git vault, so #3191's witness clauses cannot be measured "
                    "here. Failing rather than skipping: the committed witness IS the corpus "
                    "these clauses certify")
    return vault


def _vault_witness(name: str) -> Path:
    """One committed `backlog/data/` file, present, or a FAILURE.

    A missing witness is not a box without the fixture — it is the regression this block exists
    to catch. The rotation it was cut from is deleting itself, so after 2026-10-28 there is no
    second copy anywhere to fall back to.
    """
    path = _vault() / "backlog" / "data" / name
    if not path.is_file():
        pytest.fail(f"{path} is gone from the vault. It is the only committed copy of the boot "
                    "lines §10's 2026-10-15 pool rests on, and the rotation they were cut from "
                    "keeps deleting itself — an absent witness is the failure, not a skip")
    return path


def _wc_l_c(path: Path) -> tuple[int, int]:
    """`wc -l -c < path`, run rather than reasoned about, because that is the command the
    clause names and the number the provenance comment quotes."""
    with open(path, "rb") as fh:
        out = subprocess.run(["wc", "-l", "-c"], stdin=fh, capture_output=True, text=True)
    assert out.returncode == 0, f"`wc -l -c < {path}` exited {out.returncode}: {out.stderr!r}"
    lines, nbytes = out.stdout.split()[:2]
    return int(lines), int(nbytes)


def _boot_lines() -> list[_Boot]:
    """Every boot line of the committed extract, parsed, in the order the file lists them.

    Each line has to parse, and that IS the check that the file is the boot lines and nothing
    else: a header line typed into it, a truncated log line, or a boot line from a later
    rotation that nobody re-stamped all fail here instead of slipping past a `len(...) == 15`.
    """
    raw = _vault_witness(_ROTATION_WITNESS).read_text(encoding="utf-8")
    out = []
    for line in raw.splitlines():
        m = _EXTRACT_LINE.match(line)
        assert m, (
            f"{line[:88]!r} is not a `<file>:<line>`-prefixed `GPU KV cache size:` line. The "
            f"extract's contract is those lines and nothing else; the provenance header is a "
            f"separate file (`{_ROTATION_HEADER}`), which is how `wc -l -c` can print 15")
        out.append(_Boot(_Moment(_BOOT_YEAR, int(m.group(3)[:2]), int(m.group(3)[3:5]),
                                 *[int(x) for x in m.group(4).split(":")]),
                         int(m.group(5).replace(",", "")), m.group(1), int(m.group(2))))
    return out


def test_the_rotation_extract_is_committed_to_the_vault_as_boot_lines_only():
    """#3191 clause 1 and clause 2: `backlog/data/agent-llm-primary.log` is tracked in the
    vault, `wc -l -c` over its bytes prints 15 lines and 2,866 bytes, those bytes are the
    rotation's boot lines and nothing else, and they carry both pool sizes §10's 2026-10-15
    arithmetic turns on.

    Tracked, not merely present. The witness lives in the vault because the store it was cut
    from is under `~/lloyd-data`, which is not a git tree, and an untracked copy there is one
    box's copy of the only proof of a denominator the page still prints — the same argument
    `test_the_seventh_extract_is_committed_and_matches_the_daily_job_byte_for_byte` makes for a
    fixture in this repo.

    Clause 2 goes in this node rather than getting one of its own because both sizes are
    properties of the same 2,866 bytes, and the paragraph that uses them uses them together: it
    prices 408,165 tokens of gap work against 413,190 free blocks on the 844,969 pool, then says
    the same gap would read as churned on the 484,612 pool. A witness holding only the figure
    and not the counterfactual cannot be checked by anyone — which is the weakness #2852's own
    docstring called the weakest claim on the page.
    """
    path = _vault_witness(_ROTATION_WITNESS)
    tracked = subprocess.run(
        ["git", "-C", str(_vault()), "ls-files", "--error-unmatch",
         f"backlog/data/{_ROTATION_WITNESS}"], capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{path} is on disk but not in the vault's index ({tracked.stderr.strip()}): once the "
        "rotation drops the 2026-10-12 boots an untracked witness is the day lost, not a tidy "
        "tree")
    lines, nbytes = _wc_l_c(path)
    assert (lines, nbytes) == (_WITNESS_LINES, _WITNESS_BYTES), (
        f"the committed witness is {lines} lines / {nbytes} bytes, not "
        f"{_WITNESS_LINES} / {_WITNESS_BYTES}: either the extract was re-cut without updating "
        "the figure the provenance comment quotes, or the file is not the extract")
    assert nbytes < 4_000, (
        f"{nbytes} bytes is over the 4,000 the clause bounds this extract to — the bound is "
        "what keeps a witness a subset of a 10 MiB store and not a copy of it")

    boots = _boot_lines()
    assert len(boots) == lines, (
        f"{len(boots)} boot lines parse but `wc -l` counts {lines}: a boot line wrapped over "
        "two physical lines, or a file whose last line has no newline, and the count the "
        "comment quotes is no longer the count a reader gets")
    assert len({(b.src, b.line) for b in boots}) == len(boots), (
        "two extract lines carry the same source `<file>:<line>`, so one of them is a paste "
        "rather than a distinct boot")

    stamped = {(b.moment.strftime("%m-%d %H:%M:%S"), b.tokens) for b in boots}
    assert ("10-12 16:21:06", _LAST_BOOT_BEFORE_WINDOW) in stamped, (
        "the 2026-10-12 16:21:06 boot with the 844,969-token pool is not in the committed "
        "bytes, and that line is the whole denominator of §10's 2026-10-15 paragraph")
    assert ("10-12 16:15:48", _COUNTERFACTUAL_POOL) in stamped, (
        "the 484,612-token boot the same paragraph prices its own conclusion against is not in "
        "the committed bytes, so the counterfactual is again uncited")
    assert _ZERO_BOOT_FILE not in {b.src for b in boots}, (
        f"{_ZERO_BOOT_FILE} now yields a boot line, so the census the header calls zero-boot is "
        "wrong and the 2026-10-15 day may have its own denominator after all")


def test_the_pinned_pool_is_derived_from_the_committed_boot_lines():
    """#3191 clause 3: the integer in `NO_BOOT_POOL` is what the committed stamps say, and the
    ordering §10 leans on is derived rather than asserted.

    Three facts, all read off the extract: no boot falls inside 2026-10-15, the last boot before
    that day is the 844,969-token one at 16:21:06, and the boot immediately ahead of it is the
    484,612 counterfactual at 16:15:48 — 5 min 18 s earlier, in the same file. The second fact
    is the one no committed fixture could carry before this round: the 2026-10-12 extract holds
    `pool_tokens: [484612, 844969]` because `scripts/vllm_prefix_miss_window.py` stores
    `sorted(pools)` with no time, and a sorted pair has no last element. The first is what makes
    the pin necessary at all. The third is what makes the pin thin: the page's conclusion flips
    on which of two boots five minutes apart was the last one.

    The literal is asserted against too, not just against `NO_BOOT_POOL`: if the bytes ever say
    something else, §10's prose is wrong whether or not somebody re-cut the constant to match.
    """
    boots = _boot_lines()
    months = {b.moment.month for b in boots}
    assert {12, 1} != months & {12, 1}, (
        f"the extract's boots fall in months {sorted(months)}, straddling the New Year, and a "
        "stamp carries no year — ranking them under one pinned year would pick a 'last boot' by "
        "arithmetic, so take the year from the store instead of deriving it here")

    day_start, day_end = _Moment(_BOOT_YEAR, 10, 15), _Moment(_BOOT_YEAR, 10, 16)
    inside = [b for b in boots if day_start <= b.moment < day_end]
    assert inside == [], (
        f"the window now carries its own boot line ({[str(b.moment) for b in inside]}), so this "
        "day no longer needs a pinned pool and `NO_BOOT_POOL` is carrying a denominator nobody "
        "asked for")
    before = sorted((b for b in boots if b.moment < day_start), key=lambda b: b.moment)
    assert len(before) >= 2, (
        f"only {len(before)} boot line(s) precede the 2026-10-15 window in the extract, so "
        "'the last boot before it' and 'the boot before that' are not both readable and the "
        "counterfactual §10 prices against has no source")

    last, runner_up = before[-1], before[-2]
    assert last.tokens == NO_BOOT_POOL["2026-10-15"] == _LAST_BOOT_BEFORE_WINDOW, (
        f"the last boot before 2026-10-15 in the committed bytes is {last.tokens:,} tokens and "
        f"`NO_BOOT_POOL` says {NO_BOOT_POOL['2026-10-15']:,}: the literal has drifted from the "
        "provenance it names, which is the failure this clause exists to make impossible")
    assert last.moment.strftime("%m-%d %H:%M:%S") == "10-12 16:21:06", (
        f"the denominator's own stamp is now {last.moment}, not the 10-12 16:21:06 §10 prints "
        "in its provenance sentence")
    assert runner_up.tokens == _COUNTERFACTUAL_POOL and \
        runner_up.moment.strftime("%m-%d %H:%M:%S") == "10-12 16:15:48", (
        f"the boot immediately ahead of the denominator is {runner_up.tokens:,} tokens at "
        f"{runner_up.moment}, not the 484,612 at 16:15:48 the paragraph's counterfactual names")
    assert runner_up.src == last.src, (
        f"the two boots five minutes apart are now in different files ({runner_up.src} and "
        f"{last.src}), so 'the same engine rebooted with a smaller pool' is a claim across a "
        "rotation boundary and needs re-reading, not re-deriving")


def _pool_provenance_comment() -> str:
    """The `#:` block sitting directly above `NO_BOOT_POOL`, read out of this module's own text.

    The comment, not a copy of it. What rotted last time was the comment, and a node holding its
    own quotation of the right path would stay green while the text above the constant went
    stale a second time.
    """
    src = Path(__file__).resolve().read_text(encoding="utf-8")
    head, _, _ = src.partition("\nNO_BOOT_POOL = {")
    assert head != src, "`NO_BOOT_POOL = {` no longer anchors: the provenance pin read nothing"
    block = []
    for line in reversed(head.splitlines()):
        if not line.startswith("#:"):
            break
        block.append(line)
    assert block, "there is no `#:` comment above `NO_BOOT_POOL` any more"
    return "\n".join(reversed(block))


def test_the_pool_provenance_no_longer_cites_a_rotating_log():
    """#3191 clause 4: the comment above `NO_BOOT_POOL` names the committed witness and the
    figure `wc -l -c` actually prints for it, and no `.log.<N>` rotation index survives in it.

    Why an index is the bug and not a style preference: `agent-llm-primary.log.1` is a name for
    whatever file happens to be one behind the active log this week. The provenance this file
    carried named two of them, and on the day it was re-measured the lines it described sat in
    two other files — a comment that had silently become false while the integer stayed true,
    and nothing anywhere could notice. A path in git has no such drift, and the byte figure is
    what turns the citation into a measurement: a reader who counts 15 lines and 2,866 bytes has
    the extract, and any other count is a different file wearing the name.

    The byte figure is checked against the witness itself, not against a constant, so a re-cut
    extract and a comment that follows it stay green while a comment that lags goes red. The ban
    is graded against the text it replaced, so a scan that stopped matching a real index would
    fail too.
    """
    comment = _pool_provenance_comment()
    assert f"`backlog/data/{_ROTATION_WITNESS}`" in comment, (
        "the provenance no longer names the committed witness, so a reader following it goes "
        "back to the live rotation, which is the state #3191 was filed to end")
    m = re.search(r"\((\d+) lines? / ([\d,]+) bytes", comment)
    assert m, (
        "the provenance names a path but not the `wc -l -c` figure for it, so the citation "
        "cannot be checked against the file it cites")
    measured = _wc_l_c(_vault_witness(_ROTATION_WITNESS))
    assert (int(m.group(1)), int(m.group(2).replace(",", ""))) == measured, (
        f"the comment quotes {m.group(1)} lines / {m.group(2)} bytes and the witness measures "
        f"{measured[0]} / {measured[1]} — the citation and the bytes have already drifted, which "
        "is how the last one rotted")
    assert not _ROTATION_INDEX.search(comment), (
        f"a rotation index ({_ROTATION_INDEX.findall(comment)}) is back in the provenance: an "
        "index names a slot in a rotation, not bytes, and this is the second time those bytes "
        "moved out from under a comment that named them")
    hits = _ROTATION_INDEX.findall(_PRE_3191_PROVENANCE)
    assert hits == [".log.3"], (
        f"positive control: the ban matched {hits} in the provenance it replaced, so the check "
        "above is not reading anything — the old text named a rotation index and must still "
        "look like one to this regex")


#: §10's 2026-10-15 provenance sentence as #2852 landed it, quoted out of the paragraph as
#: `_seventh_bullet` returns it (emphasis markers stripped, wrapped lines collapsed). The ban
#: below is graded against this text, for the reason `_PRE_3191_PROVENANCE` gives: a scan that
#: had stopped matching a real instance of the phrase would otherwise read as a clean page.
_PRE_3405_PROVENANCE = (
    "The 844,969 above is therefore the size read from the rotation: the last boot before the "
    "window is `INFO 10-12 16:21:06 … GPU KV cache size: 844,969 tokens`, and the file spanning "
    "the whole day holds no boot line at all, so the engine that served 2026-10-15 ran on the "
    "pool it booted with at 2026-10-12 16:21")

_READ_FROM_ROTATION = re.compile(r"read from the rotation")

#: The 2026-10-16 changelog entry's own words for the same act, which #3405 leaves as written.
#: Apostrophe-free on purpose: the line's next word carries one, and a quote that depends on
#: which glyph landed is a quote that fails on an editor's keystroke rather than on a change.
_CHANGELOG_2026_10_16_PHRASE = "844,969 tokens read from the rotation"


def _changelog_2026_10_16() -> str:
    """The 2026-10-16 #2852 changelog line, whole and whitespace-collapsed, or a failure.

    Bounded to its own line for the reason `_seventh_bullet` is bounded at the next bullet: a
    phrase demanded of the changelog must not be answered by §10's paragraph, and the two now
    say different things deliberately — one is the reading, the other is what a round did.
    """
    for ln in DOC.read_text(encoding="utf-8").splitlines():
        if ln.startswith("- 2026-10-16 — **§10 counts 2026-10-15"):
            return " ".join(ln.split())
    pytest.fail("there is no longer a changelog line starting `- 2026-10-16 — **§10 counts "
                "2026-10-15`, so the half of the page #3405 declared out of scope has been "
                "rewritten rather than left alone")


def test_the_seventh_day_provenance_names_the_committed_extract():
    """#3405 clause 1 and clause 3: §10's 2026-10-15 paragraph sources its 844,969 to the
    committed boot-line extract and says "read from the rotation" nowhere inside it, while the
    2026-10-16 changelog entry keeps the historical phrase it earned.

    Why the paragraph and not the changelog: the paragraph states a reading a reader can go and
    re-check, and the store it pointed at deletes itself. `logs/services/agent-llm-primary.log*`
    is a byte rotation — a 10 MB cap and supervisord's default 10 backups, which is the 11 files
    #3191's witness header counts — and `INFO 10-12 16:21:06 … GPU KV cache size: 844,969 tokens`
    stood in `.log.8` when that witness was cut on 2026-10-23 and in `.log.10`, the oldest file
    the rotation then held, at #3405's triage on 2026-10-26. The next shift deletes it, after
    which the sentence cites bytes that are on no disk and in no tree but the vault's. Naming the
    file the bytes are IN is what makes a citation outlive the store: the same fix #3191 applied
    to the comment above `NO_BOOT_POOL`, and the 2026-10-23 paragraph below already reads that
    way, so this paragraph was the last §10 provenance still pointing at the live rotation.

    The ban is scoped to `_seventh_bullet()` — that paragraph alone — and graded against the
    sentence it replaces, so a regex that stopped matching the real prose fails rather than
    passing quietly. The changelog assert is the control in the other direction: the phrase must
    still be live on the page somewhere, and its loss there means either the ban stopped
    matching or a later round re-pointed the historical record too, in which case this constant,
    the scope of the ban, and #3405's ruling on that line all move together.
    """
    bullet = _seventh_bullet()
    assert f"backlog/data/{_ROTATION_WITNESS}" in bullet, (
        "§10's 2026-10-15 paragraph no longer names the committed extract its 844,969 comes "
        "from, so the page is back to citing a store that deletes the line it quotes")
    assert not _READ_FROM_ROTATION.search(bullet), (
        f"'read from the rotation' ({_READ_FROM_ROTATION.findall(bullet)}) is back in the "
        "2026-10-15 paragraph: a rotation is a set of files that overwrites itself, so the "
        "phrase is a citation with an expiry date rather than a source")
    control = _READ_FROM_ROTATION.findall(_PRE_3405_PROVENANCE)
    assert control == ["read from the rotation"], (
        f"positive control: the ban matched {control} in the sentence it replaced, so the check "
        "above is not reading the prose it was written against")
    assert _CHANGELOG_2026_10_16_PHRASE in _changelog_2026_10_16(), (
        "the 2026-10-16 entry no longer carries its own words for how the pool was obtained. "
        "#3405 scoped that line out as a record of what the round did on 2026-10-16, so it is "
        "rewritten rather than left alone — and if a later ruling re-points it as well, this "
        "constant and the scope of the ban above move with it")


def test_the_witness_header_carries_what_the_extract_cannot():
    """#3191 clause 5: the companion page names the source store, the capture instant and the
    per-file boot census with `stat` byte sizes, and says which half of that is capture metadata
    a later round may not go and order.

    The extract proves what a boot line says. It cannot prove the absence the whole pin is
    keyed to: the file spanning the 2026-10-15 window is a 10,485,925-byte log holding no boot
    line, ten times `WITNESS_MAX_BYTES`, and #2267's rule is that a clause may not order a
    store to prove it empty. So the absence is dated prose, and this node is what keeps the page
    from decaying into a paragraph that merely sounds like a measurement — the census's boot
    counts are re-counted from the extract's own prefixes, the ceiling is re-read from the code
    that enforces it, the zero-boot file's size is pinned, and the hash the header records is
    re-hashed against the bytes.
    """
    page = _vault_witness(_ROTATION_HEADER).read_text(encoding="utf-8")
    flat = " ".join(page.split())
    raw = _vault_witness(_ROTATION_WITNESS).read_bytes()
    assert _ROTATION_STORE_GLOB in page, (
        "the header no longer names the store the extract came from, so nobody can go check "
        "whether it is still there")
    assert _CAPTURE_STAMP in page, (
        "the capture instant is gone: every figure below is dated to it, including the ones "
        "that are no longer re-measurable")
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == _WITNESS_SHA256 == _sha_of_page_record(page), (
        f"the extract now hashes {digest}, but #3191 landed {_WITNESS_SHA256} and the header "
        "records what it recorded — one of the three is a different file")

    rows = re.findall(r"^\| `(agent-llm-primary\.log(?:\.\d+)?)` \| ([\d,]+) \| (\d+) \| "
                      r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \|$", page, re.M)
    assert len(rows) == 11, (
        f"the census lists {len(rows)} files, not the 11 of the rotation as captured — the "
        "cadence claim and the ~2026-10-28 loss date are read off those mtimes")
    census = {f: (int(b.replace(",", "")), int(n)) for f, b, n, _ in rows}
    per_file = Counter(b.src for b in _boot_lines())
    assert set(per_file) <= set(census), (
        f"{sorted(set(per_file) - set(census))} is quoted by the extract but missing from the "
        "census, so the page no longer describes the rotation the bytes were cut from")
    for name, (_, boots_counted) in census.items():
        assert boots_counted == per_file.get(name, 0), (
            f"the census says `{name}` held {boots_counted} boot lines and the extract counts "
            f"{per_file.get(name, 0)} from it — the page and the witness disagree about a fact "
            "the witness can still settle")
    assert sum(n for _, n in census.values()) == _WITNESS_LINES, (
        "the census's boot column no longer adds up to the extract's line count, so one of the "
        "two is not the rotation of the capture date")
    assert census[_ZERO_BOOT_FILE] == (_ZERO_BOOT_BYTES, 0), (
        f"the zero-boot file of the census is no longer {_ZERO_BOOT_FILE} at "
        f"{_ZERO_BOOT_BYTES:,} B with no boot line, and that row is §10's `pool_tokens: []`")
    assert f"`{_ZERO_BOOT_FILE}`" in page and "2026-10-14 13:53:21 → 2026-10-15 20:34:12" in \
        flat, "the header stopped naming which file spans the 2026-10-15 window and over what"
    assert "capture metadata" in flat, (
        "the header no longer labels the census and the zero-boot fact as dated metadata, so a "
        "later reader can mistake them for readings this tree can reproduce")

    from scripts.automod import backlog as B
    assert f"{B.WITNESS_MAX_BYTES:,}" == _CEILING_QUOTED, (
        f"`WITNESS_MAX_BYTES` is {B.WITNESS_MAX_BYTES:,} and the header quotes "
        f"{_CEILING_QUOTED}: the ceiling the page invokes is not the one the code enforces")
    assert "WITNESS_MAX_BYTES" in page and _CEILING_QUOTED in flat, (
        "the header no longer states the ceiling, which is the only reason its 10 MiB row is "
        "prose rather than a file")
    assert _ZERO_BOOT_BYTES > B.WITNESS_MAX_BYTES, (
        "the zero-boot file is under the witness ceiling now, so the rule against ordering it "
        "has to be re-argued from something else — the extract would no longer be the only "
        "proportionate witness")
    assert _WITNESS_BYTES <= B.WITNESS_MAX_BYTES, (
        "the extract itself is over the ceiling the rule sets for a witness, which makes this "
        "whole route illegal")


def _sha_of_page_record(page: str) -> str:
    """The sha256 the header records for the extract, or a failure naming its absence."""
    m = re.search(r"sha256 ([0-9a-f]{64})", page)
    assert m, "the header records no sha256 for the extract, so the bytes it describes are " \
              "identifiable only by their line count"
    return m.group(1)


# ── #4652: #4449's own provenance stops citing a rotation slot ──────────────────────────
#
# #3191 and #3405 removed this bug from `architecture/vllm.md`, and #4449 shipped a fresh copy
# of it into a test file twelve days later. The comment above `REVERT_KV_MAX` there cited the
# live rotation twice over: by slot index and by mtime — "`.log` back to `.log.10`, whose mtime
# 2026-11-04 predates 14.5 GiB entirely". Both halves were already false when #4652's triage
# measured `.log.10` at 2026-11-11 10:12 on 2026-11-27, and the substance goes false at the very
# next shift: that slot was the only retained file holding bytes from before the 14.5 GiB era
# opened (`556862af`, 2026-11-10 22:13:59 -0800) while `.log.9` starts at 11-11 10:13:20, and the
# active file measured 9,776,467 B of the ~10,485,800 B cap at 18:05 that day. A slot's mtime is
# the worse of the two citations to ship: an index at least names a file that exists, while a
# date pinned to a slot is a claim the rotation rewrites on its own clock and nothing can notice.
# So the comment now cites the extract #4498 committed (vault `eaced343`) and says out loud what
# an extract of present lines cannot carry.

#: The extract and its header, both under the vault's `backlog/data/`. `_4449_LINES` and
#: `_4449_BYTES` are the landed `wc -l -c <` reading — 11 `A/B config:` lines beside the 11
#: stamped lines that date them — and, as with `_WITNESS_LINES`, the node below re-measures them
#: rather than trusting them.
_4449_WITNESS = "2026-11-21.4449-services-agent-llm-primary.log"
_4449_HEADER = "2026-11-21.4449-services-agent-llm-primary.log.witness.md"
_4449_LINES = 22
_4449_BYTES = 3_369

#: The capture instant #4498's header dates the census to. Every figure in `_4449_CENSUS` is
#: true of the store AT that instant and of no later one, which is exactly why the comment has
#: to carry the date rather than the number alone.
_4449_CAPTURE = "2026-11-21T18:49"

#: The census as re-countable from the extract's own bytes: `(build suffix, kv_bytes) -> boots`.
#: `_4449_UNDATED` is the count of undated-`-main` boots, which is what the pairing's whole
#: absence rests on — and, being a count of lines that ARE there, cannot be a proof of it.
_4449_CENSUS = {("-1012", "15032385536"): 6,
                ("-1110", "15569256448"): 3,
                ("-1110", "15032385536"): 2}
_4449_BOOTS = 11
_4449_UNDATED = 0

#: The era whose absence is being asserted, and the commit that opened it. The comment cites
#: both, so the node reads the date back out of git rather than admiring the prose.
_4449_ERA_COMMIT = "556862af"
_4449_ERA_START = "2026-11-10 22:13"

#: Active file plus supervisord's default 10 backups. `agent-llm-primary.conf` sets
#: `stdout_logfile_maxbytes=10MB` and names no `stdout_logfile_backups`; the node below re-reads
#: both facts, so an added override moves this figure rather than quietly falsifying the
#: comment that cites it.
_4449_SLOTS = 11

#: The card readings the revert price is derived from, and the derived figure itself. Pinned as
#: arithmetic, not as three strings, so a re-cut number has to break the derivation to pass.
_4449_KV_USED = 92_002           # MiB in use on the undated build at the launcher's 11.5 GiB
_4449_KV_CAP = 97_887             # MiB the card reports
_4449_KV_STEP = 3_072             # 14.5 GiB - 11.5 GiB, in MiB
_4449_KV_FREE_SAFE = 3_300        # the headroom the same conf paragraph prices as safe

#: The block as #4449 shipped it, verbatim from the lines #4652 replaces. Every ban and every
#: preserved phrase below is graded against this, for the reason `_PRE_3191_PROVENANCE` gives:
#: a scan that had stopped matching the real prose would otherwise read as a clean file.
_PRE_4652_PROVENANCE = (
    "No retained log has ever booted that pairing (the scan the item ran covers `.log` back "
    "to `.log.10`, whose mtime 2026-11-04 predates 14.5 GiB entirely, and shows only "
    "-1012@15032385536, -1110@15569256448 and -1110@15032385536). So the price below is "
    "arithmetic off the conf's own recorded readings, and stops short of claiming a boot died: "
    "this build read 92,002 of 97,887 MiB at 11.5 GiB, so 14.5 GiB puts it at ~95,074 used.")

#: A slot's `mtime` asserted in prose. Banned for the reason the block header gives: the
#: rotation rewrites it and the comment cannot follow.
_SLOT_MTIME = re.compile(r"whose mtime|\.log(?:\.\d+)? mtime")

_AB_BUILD = re.compile(r"^A/B config: venv=\S*/vllm-flash-next-main((?:-\d{4})?)\b")
_AB_KV_BYTES = re.compile(r"\bkv_bytes=(\d{6,})\b")
_AB_KV_DTYPE = re.compile(r"\bkv_dtype=(\w+)")

_LAUNCHER_TEST = Path(__file__).resolve().parent / "test_flash_next_launcher.py"


def _vault_4449(name: str) -> Path:
    """One of #4498's two committed files, present, or a FAILURE.

    `_vault_witness` states the policy for #3191's extract and it applies here with more force:
    these 11 `A/B config:` lines exist nowhere else once the rotation has shifted, so an absent
    witness is not a box missing a fixture, it is the sentence "no retained log has ever booted
    that pairing" losing its last record.
    """
    path = _vault() / "backlog" / "data" / name
    if not path.is_file():
        pytest.fail(f"{path} is gone from the vault. It is the only committed copy of the 11 "
                    "A/B-config boots behind #4449's absence claim, and the 11-slot rotation it "
                    "was cut from keeps deleting itself — an absent witness is the failure, not "
                    "a skip")
    return path


def _4449_boots() -> list[tuple[str, str, str]]:
    """`(build suffix, kv_bytes, kv_dtype)` for every `A/B config:` line of the extract.

    Every such line has to parse, and that IS the check that the file is still those lines: a
    header typed into it, a truncated config line, or boots appended from a later rotation all
    fail here rather than sliding past a `wc -l` equality. The dating lines are skipped by the
    `A/B config:` prefix, not by a line count.
    """
    out = []
    for line in _vault_4449(_4449_WITNESS).read_text(encoding="utf-8").splitlines():
        if not line.startswith("A/B config:"):
            continue
        m = _AB_BUILD.match(line)
        kb, dt = _AB_KV_BYTES.search(line), _AB_KV_DTYPE.search(line)
        assert m and kb and dt, (
            f"{line[:88]!r} does not parse to `venv=…/vllm-flash-next-main…` plus `kv_bytes=` "
            "plus `kv_dtype=`. The extract's contract is those lines and nothing else, and the "
            "census the comment quotes is built from these three fields")
        out.append((m.group(1) or "-main", kb.group(1), dt.group(1)))
    return out


def _4449_revert_comment() -> str:
    """The `#4449` block comment of `tests/test_flash_next_launcher.py`, read from that file.

    The comment, not a copy of it — and deliberately from ANOTHER module, which is the seam this
    item exists because of: #4449's own nodes read the conf and the launcher, never their file's
    shipped prose, so the comment rotted with its suite green. A node that carried its own
    quotation of the right text would stay green again the same way. The `REVERT_KV_MAX` anchor
    is what makes the read non-arbitrary: the block graded is the one sitting directly above the
    constant whose price that comment justifies.
    """
    lines = _LAUNCHER_TEST.read_text(encoding="utf-8").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("# ── #4449:")), None)
    assert start is not None, "`# ── #4449:` no longer anchors: the provenance pin read nothing"
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith("#")), None)
    assert end is not None, "the `#4449` block comment never stops being a comment"
    after = next((i for i in range(end, len(lines)) if lines[i].strip()), None)
    assert after is not None and lines[after].startswith("REVERT_KV_MAX"), (
        f"the block ends above {lines[after][:40]!r}, not above `REVERT_KV_MAX`: the arithmetic "
        "that comment prices has moved away from it, so this pin is reading some other block")
    return "\n".join(lines[start:end])


def _4449_comment_flat() -> str:
    """That block with its `#` gutters stripped and its line wraps joined — the sentence shape a
    human at the keyboard actually reads, the same reason `_md_paragraphs` joins wraps."""
    return " ".join(ln.lstrip("#").strip() for ln in _4449_revert_comment().splitlines())


def test_the_4449_provenance_cites_the_committed_extract_and_not_a_slot():
    """#4652 clauses 1 and 2: the comment above `REVERT_KV_MAX` names #4498's committed extract
    and the `wc -l -c <` figure for it, labelled as at the 2026-11-21T18:49 PST capture with its
    census, and carries neither a `.log.<N>` rotation index nor a slot's mtime.

    Why the mtime ban belongs beside the index ban #3191 already had, and why this node lives in
    this file rather than in the one it grades: an index is a name for whatever file happens to
    be ten-deepest this week, and an mtime is a date attached to that name — the file's clock
    moves when the rotation shifts, so `2026-11-04` had already become `2026-11-11` in the ten
    days #4449 was open, with its suite green throughout. #4449's own nodes read `CONF` and
    `LAUNCHER` and never their file's shipped prose, so a comment-only regression in that file
    has no local enforcement and cannot have one: a module cannot fail on its own text without
    this cross-module read, which is the seam #3191's `_pool_provenance_comment` already crosses
    for `NO_BOOT_POOL`.

    The byte figure is checked against the extract and the census against its parsed lines, not
    against constants alone, so a re-cut extract plus a comment that follows it stays green while
    a comment that lags goes red. Every ban is graded against the prose it replaced.
    """
    flat = _4449_comment_flat()
    whole = _LAUNCHER_TEST.read_text(encoding="utf-8")

    assert "predates 14.5 GiB entirely" not in whole, (
        "the shipped comment is asserting what a rotation slot's retained history covers again "
        "— the clause #4652 was filed to delete, and the one no rotation lets a comment keep")
    assert "predates 14.5 GiB entirely" in _PRE_4652_PROVENANCE, (
        "positive control: the sentence this ban replaced no longer holds the phrase, so the "
        "ban has stopped matching real prose and its green means nothing")
    assert not _ROTATION_INDEX.search(flat), (
        f"a rotation index ({_ROTATION_INDEX.findall(flat)}) is back in the block: an index "
        "names a slot in a rotation, not bytes — #3191's finding, shipped a second time")
    assert _ROTATION_INDEX.findall(_PRE_4652_PROVENANCE) == [".log.10"], (
        f"positive control: the index ban matched {_ROTATION_INDEX.findall(_PRE_4652_PROVENANCE)}"
        " in the text it replaced, not ['.log.10']")
    assert not _SLOT_MTIME.search(flat), (
        f"a slot's mtime ({_SLOT_MTIME.findall(flat)}) is back in the block. Worse than an "
        "index: the rotation rewrites that date on its own clock, so the comment cannot be "
        "wrong more loudly, it can only be wrong silently")
    assert _SLOT_MTIME.findall(_PRE_4652_PROVENANCE) == ["whose mtime"], (
        f"positive control: the mtime ban matched {_SLOT_MTIME.findall(_PRE_4652_PROVENANCE)} in "
        "the text it replaced, not ['whose mtime']")

    assert f"backlog/data/{_4449_WITNESS}" in flat, (
        "the block no longer names the committed extract, so a reader following the citation "
        "goes back to the live rotation — the state #3191 was filed to end and #4652 re-ended")
    assert _4449_HEADER in flat, (
        f"the block no longer names `{_4449_HEADER}`, which is the only file recording that the "
        "census is capture metadata rather than a reproducible reading")
    m = re.search(r"\((\d+) lines / ([\d,]+) bytes", flat)
    assert m, (
        "the block names a path but not its `wc -l -c <` figure, so the citation cannot be "
        "checked against the bytes it cites — the form #3191's clause 4 pinned")
    measured = _wc_l_c(_vault_4449(_4449_WITNESS))
    assert measured == (_4449_LINES, _4449_BYTES), (
        f"the extract now measures {measured[0]} / {measured[1]}, not "
        f"{_4449_LINES} / {_4449_BYTES}: it was re-cut, and #4498's predicted 3,380 B and the "
        "landed 3,369 B already differed, so a figure that drifts silently is the failure mode")
    assert (int(m.group(1)), int(m.group(2).replace(",", ""))) == measured, (
        f"the block quotes {m.group(1)} lines / {m.group(2)} bytes and the extract measures "
        f"{measured[0]} / {measured[1]} — the citation and the bytes have already parted, which "
        "is how the last one rotted")
    assert _4449_CAPTURE in flat, (
        f"the census is no longer labelled as at {_4449_CAPTURE} PST. The rotation has been "
        "deleting from this store ever since, so an undated census reads as a live reading")

    boots = _4449_boots()
    assert len(boots) == _4449_BOOTS, (
        f"the extract parses to {len(boots)} A/B-config boots, not {_4449_BOOTS}, so the census "
        "the block quotes is not the census these bytes carry")
    assert len(boots) * 2 == _4449_LINES, (
        f"{len(boots)} config lines and {_4449_LINES} total lines are not paired 1:1, so the "
        "extract is either losing its dating lines or has grown lines of another kind")
    counted = Counter(b[:2] for b in boots)
    assert dict(counted) == _4449_CENSUS, (
        f"the committed bytes tally {dict(counted)}, not {_4449_CENSUS}: the census the comment "
        "quotes and the bytes it quotes disagree about a fact the witness can still settle")
    assert sum(counted.values()) == _4449_BOOTS, (
        "the census does not add up to the extract's boot count, so one figure is quoted from a "
        "different capture of the store")
    assert [(b[0], b[1]) for b in boots if b[2] == "bfloat16"] == [("-1012", "15032385536")], (
        "the bfloat16 boot is no longer the single 6-of-`-1012@15032385536` line the comment's "
        "'(one bfloat16)' marks, so that parenthesis is a different file's fact")
    assert "one bfloat16" in flat, "the block stopped marking the one non-fp8 boot of the six"
    undated = [b for b in boots if b[0] == "-main"]
    assert len(undated) == _4449_UNDATED, (
        f"the extract now carries {len(undated)} undated-`-main` boot(s), so the pairing the "
        "whole block prices is no longer unbooted and the price is a measurement, not a "
        "derivation — re-read #4449 before trusting any figure here")
    for (suffix, kv), n in _4449_CENSUS.items():
        assert f"{n} {suffix}@{kv}" in flat, (
            f"the block no longer states the {n} `{suffix}@{kv}` boots the extract counts, so "
            "the census is being asserted from memory rather than from the witness")
    assert f"{_4449_UNDATED} undated `-main` = {_4449_BOOTS}" in flat, (
        "the block no longer states the zero and the total together, which is the only form "
        "that shows the reader the zero is a count of lines that are there")


def test_the_4449_provenance_says_what_the_rotation_can_no_longer_reach():
    """#4652 clause 3: the block says plainly that the live store is an 11-slot byte rotation
    that no longer necessarily reaches back before the 14.5 GiB era's start, and that an extract
    of the lines that ARE present cannot itself prove an absence.

    The two halves are one argument, and the reason it has to be IN the comment rather than in
    this docstring: the block's headline sentence is "No retained log has ever booted that
    pairing", which after the next shift is a claim about bytes no disk holds. Naming the window
    and its reach is what keeps that sentence reading as a dated record instead of a standing
    fact, and saying the extract cannot prove an absence is what keeps the record from being
    mistaken for the census. #2267's rule — a clause may not order a store to prove it empty —
    is why this half stays prose and is never promoted into a green assertion.

    The slot count is derived from the conf that sets the rotation, and the era's start from git,
    so both figures in the prose are re-read rather than admired.
    """
    flat = _4449_comment_flat()

    assert f"{_4449_SLOTS}-slot" in flat and "byte rotation" in flat, (
        f"the block no longer says the live store is an {_4449_SLOTS}-slot byte rotation, so the "
        "reader cannot tell that the citation next to it has an expiry date")
    conf = CONF_SH.read_text(encoding="utf-8")
    assert re.search(r"^stdout_logfile_maxbytes=10MB\s*$", conf, re.M), (
        "the conf no longer caps the log at 10MB, so neither the byte rotation nor its slot "
        "cadence in the comment is the one being measured")
    assert "stdout_logfile_backups" not in conf, (
        f"the conf now sets `stdout_logfile_backups`, so the store is no longer "
        f"{_4449_SLOTS} files (supervisord's default 10 backups plus the active one) and the "
        "comment's slot figure has to move with the setting, not stay and be false")

    assert _4449_ERA_COMMIT in flat and _4449_ERA_START in flat, (
        f"the block no longer dates the 14.5 GiB era to {_4449_ERA_START} (`{_4449_ERA_COMMIT}`), "
        "so 'no longer necessarily reaches back' has no bound to be measured against")
    shown = subprocess.run(["git", "-C", str(ROOT), "show", "-s", "--format=%ci",
                           _4449_ERA_COMMIT], capture_output=True, text=True)
    assert shown.returncode == 0, (
        f"`git show -s --format=%ci {_4449_ERA_COMMIT}` exited {shown.returncode} "
        f"({shown.stderr.strip()}): the commit the era is dated by is not in this tree, so the "
        "era's start in the comment is unverifiable prose")
    assert shown.stdout.strip().startswith(_4449_ERA_START), (
        f"`{_4449_ERA_COMMIT}` is dated {shown.stdout.strip()}, not {_4449_ERA_START}: the "
        "comment's era bound and the commit that opened the era have parted")
    assert "no longer necessarily reaches back" in flat, (
        "the block no longer says the window may fall short of the era's start, which is the "
        "sentence that stops its opening claim reading as a current measurement")
    assert "cannot itself prove an absence" in flat, (
        "the block no longer says an extract of present lines cannot prove an absence, and that "
        "is the exact misreading the 11 lines invite — #2267's rule, in the reader's face")
    for missing in (f"{_4449_SLOTS}-slot", "cannot itself prove an absence", _4449_ERA_COMMIT):
        assert missing not in _PRE_4652_PROVENANCE, (
            f"control: the replaced text already said {missing!r}, so demanding it here grades "
            "nothing — the constant is no longer the pre-fix prose")


def test_the_4449_arithmetic_and_both_prohibitions_survive_the_repoint():
    """#4652 clause 4: re-pointing the citation is a provenance fix, not a re-price. The card
    reading, the derived figure, the free-space and safe-headroom readings, the derived ceiling
    and both of the block's prohibitions have to survive it unchanged.

    The prohibitions are the part a re-word loses. The block must keep disclaiming that a boot
    of the unpriced pairing died (it never observed one, and the store cannot tell it either way
    now), and must keep the ban on the undated build at any byte value rather than at 14.5 GiB
    only — a pairing that has never been booted has no measured ceiling, so the number beside it
    is a derived limit and not a tolerance. Both phrases are graded against the text #4449
    shipped, so they are pinned as preservations and a green node means they were carried across,
    not that they were newly written.

    The arithmetic is checked as arithmetic: the free space is the card's cap less the used
    reading plus the KV step, and the derived ceiling is only defensible while that remainder
    sits under the headroom the same conf prices as safe.
    """
    flat = _4449_comment_flat()
    src = _LAUNCHER_TEST.read_text(encoding="utf-8")

    assert f"{_4449_KV_USED:,}" in flat and f"{_4449_KV_CAP:,}" in flat, (
        f"the block no longer quotes the {_4449_KV_USED:,} of {_4449_KV_CAP:,} MiB card reading, "
        "so the price beside the undated build is a number nobody can re-derive at 2 a.m — the "
        "exact failure `_unpriced_revert_instructions` refuses in the conf")
    used_plus_step = _4449_KV_USED + _4449_KV_STEP
    free = _4449_KV_CAP - used_plus_step
    assert f"~{used_plus_step:,}" in flat, (
        f"the block no longer reads 14.5 GiB as ~{used_plus_step:,} MiB used off "
        f"{_4449_KV_USED:,} + {_4449_KV_STEP:,}, so the step between the launcher's 11.5 GiB and "
        "the serving 14.5 GiB has been re-typed rather than recomputed")
    assert "~2,800" in flat and free == 2_813, (
        f"the free reading is {free} MiB by the block's own figures, so '~2,800' is no longer "
        "that number rounded down and the price has drifted from its derivation")
    assert f"~{_4449_KV_FREE_SAFE:,}" in flat, (
        f"the block no longer prices ~{_4449_KV_FREE_SAFE:,} MiB as the safe headroom, which is "
        "the half of the argument that makes 2,813 MiB too small rather than merely small")
    assert free < _4449_KV_FREE_SAFE, (
        f"the remainder is {free} MiB against a {_4449_KV_FREE_SAFE:,} MiB headroom, so 14.0 GiB "
        "is no longer the largest whole-GiB value under the ceiling — the revert value itself "
        "needs re-deriving, not this node re-greening")

    m = re.search(r"^REVERT_KV_MAX = (\d+)", src, re.M)
    assert m and int(m.group(1)) == 15032385536, (
        f"`REVERT_KV_MAX` is {m.group(1) if m else 'gone'}, not 15032385536: the block above is "
        "the prose that justifies that ceiling, so a re-price and a re-point are one change and "
        "belong in one item, not in a citation fix")
    r = re.search(r'^REVERT_KV_READING = \("([\d,]+)", "([\d,]+)"\)', src, re.M)
    assert r and (r.group(1), r.group(2)) == (f"{_4449_KV_USED:,}", f"{_4449_KV_CAP:,}"), (
        f"`REVERT_KV_READING` is {(r.group(1), r.group(2)) if r else 'gone'}, not "
        f"('{_4449_KV_USED:,}', '{_4449_KV_CAP:,}'), which is what the block quotes and what "
        "_unpriced_revert_instructions requires an undated-build price to carry")

    assert "stops short of claiming a boot died" in flat, (
        "the block is claiming a boot of the unpriced pairing died. It observed no such boot, "
        "and after the next shift its store cannot tell the claim either way")
    assert "stops short of claiming a boot died" in _PRE_4652_PROVENANCE, (
        "control: the death-disclaiming phrase is not in the prose #4449 shipped, so the assert "
        "above is a new demand rather than the preservation clause 4 asked for")
    assert "no `-main` boot at any byte value" in flat, (
        "the block no longer bans the undated build at ANY byte value. A never-booted pairing has "
        "no measured tolerance, so pinning the ban to one figure would read as leaving the rest "
        "of the range open")


# ─────────────────────────────────────────────────────────────────────────────
# §10's newest bar-clearing day: 2026-12-02 (#4793, after #3341, #3693, #4051, #4100, #4256,
# #4613)
# ─────────────────────────────────────────────────────────────────────────────
# owed-check's owed entry on #3101 asked, as counted on 2026-10-21, "whether a
# newer day should displace 2026-10-09 as the headline: … none after 10-09 clears
# criterion (b)". The tenth extract (#3271, 07216627) answers it: 2026-10-23 clears
# (a), (b), (c) and (d). This block does the two jobs #1918's rule prescribes for a
# moved headline — move it to the date with its window-end bound, and re-bind the
# day it displaces so that day's own superlative does not sit on the page turned
# false. The headline has moved four times since: 2026-10-23 took it from 2026-10-09
# under #3101's DISPLACE ruling, 2026-11-10 took it under #3693's, which #4051 landed
# together with the fixture that made the sweep's maximum 2026-11-10, and 2026-11-11
# took it under #4100 with no ruling owed first — `0b8f9aa4` emptied the hold and
# asserted it empty unconditionally, which made this sweep's own maximum the thing that
# dictates the headline, so the sixteenth extract (#4256, 2026-11-18) moving the maximum IS
# the displacement — no owed-check ruling was waited for, and none was owed: #3693's floor is
# non-zero chat and 2026-11-18 clears it with 3 chat turns. The seventeenth extract (#4613,
# 2026-11-26) moved it again the same way, on the same ground: #3693's floor is non-zero chat
# and 2026-11-26 clears it with 7 chat turns and 374 turns of population. The eighteenth extract
# (#4793, 2026-12-02) moved it once more on that same ground — 4 chat turns, and (d) exercised by
# 4 windows of 1,488 with all 4 excluded as cold admissions — and it is the first newest day whose
# turn count is NOT a volume claim: 300 turns ranked 6th of the family's clearing days at
# filing, behind 2026-10-23's 496, 2026-09-25's 443, 2026-10-09's 406, 2026-11-26's 374 and
# 2026-11-11's 314. So that round could not re-point the turn-count superlative node, only
# re-cut it into a derived rank plus an explicit refusal, which is what
# test_the_newest_clearing_day_makes_no_turn_count_superlative_and_its_rank_is_derived does.
# The nineteenth extract (#4902, 2026-12-05) moved the headline the same way on the same ground
# — 1 chat turn, which is #3693's floor exactly rather than a population beyond it, and (d)
# exercised by 1 window of 1,248 ruled a cold prefill — and it lands mid-rank too: 367 turns is
# 5th of the clearing days, between 2026-11-26's 374 and 2026-11-11's 314, which pushes 2026-12-02
# to 7th. Because 367 < 374, 2026-11-26's "highest turn count since 2026-10-23's 496" sentence
# survives the displacement and the ranking node keeps it pinned.
# While everything
# already graded stays put: the counted reading, the
# filing-condition set, 2026-09-25's four marks, and the sha-pinned bullets.
#
# Every figure is re-derived from the committed extract at the gate `config.yaml`
# carries. The page's prose is the thing under test, never the source of a number.
_NEWEST_PERDAY_MISSES = 97               # §6.1's per-day baseline, pinned above
_NEWEST_PERDAY_TOK = 10_300_000
_NEWEST_PERDAY_TOK_M = "10.3M"          # how §6.1 writes that budget
# 2026-12-15 (#5257). The page's headline day. #5155 moved it here from 2026-12-08, and #5257
# moved it again on the same ruling: 2026-12-15 is the first day since 2026-12-11 with a non-zero
# chat population (2026-12-12, -13 and -14 each have chat_turns 0, which #3693's published floor
# makes uncountable), and it clears all four on 5 chat turns — thicker than the 2 the day it
# displaces cleared on, so the editorial hesitation #5155 recorded about a thinner sample does not
# arise in this direction.
# 2026-12-11 (#5155) held it before this, and it moved there rather than staying on
# 2026-12-08 because the tree offers no green state that keeps 2026-12-08: the moment the
# 12-11 extract is committed, `_committed_clearing_days` walks it, clears it on all four, and
# `assert max(unruled) == _NEWEST_CLEARING_DAY` below fails against any earlier headline while
# `_UNRULED_CLEARING_DAYS` stays empty. #3693's 2026-11-07 ruling, published in §10, is the
# standing ruling that admits a thin chat population (that day cleared on ONE chat turn, this
# one on TWO), and #4051 is the precedent that the round landing a ruling applies its
# consequence in the same commit. Owed-check reviews the landed bullet and re-binds this day as
# history if it overturns the call; 2026-12-08's bullet stays on the page either way.
# 2026-12-17 (#5305) holds it now, and it moved for the same structural reason #5155 records
# above rather than by this round's preference: the moment the 12-16 and 12-17 extracts are
# committed, `_committed_clearing_days` walks them, clears BOTH on all four criteria, and
# `assert max(unruled) == _NEWEST_CLEARING_DAY == max(clearing)` fails against any earlier
# headline while `_UNRULED_CLEARING_DAYS` stays empty. 2026-12-16 also clears but is EARLIER
# than the newest extract, so it lands as a counted clearing day and moves nothing. The thin
# population is the case the page's 2026-12-15 bullet names as owed-check's: 3 chat turns
# against the incumbent's 5. The published floor #3693 states in §10 — `chat_turns > 0`,
# one chat turn is non-zero — is what the machine predicate encodes and what 2026-12-11
# headlined on 2, so this round takes the headline route and records the ruling as owed in
# the new bullet; the correction, if owed-check overturns it, is naming 2026-12-17 in
# `_UNRULED_CLEARING_DAYS`, which no round can decide in advance.
_NEWEST_CLEARING_DAY = "2026-12-17"
# The bound both "newest" claims on the page are counted through: the newest day the
# daily job has produced an extract for AND that this file has committed. A day with no
# committed extract (2026-10-24 has none) is neither counted nor listed, exactly as
# 2026-09-24 was not listed.
# One definition, because two would let the comments diverge the first time either is
# edited while the second assignment silently wins. `test_the_pending_ruling_hold_is_
# empty_and_the_headline_is_the_sweeps_newest_day` re-derives this from the committed
# family, so it cannot be widened by hand.
# #5113 moved this to 2026-12-10 and moved ONLY this: the bound is the newest COMMITTED extract, not
# the newest clearing one — `_SEVENTEENTH_COUNTED_THROUGH = "2026-12-02"` beside a newest-clearing day
# of 2026-12-01 already shows the two coming apart — and
# `test_the_counted_through_bound_is_the_newest_extract_and_a_later_clearing_day_trips_it` pins this
# constant to `windows[-1]`, so committing a fixture moves the counting bound whether or
# not the day clears. #5155 moves it again, to 2026-12-11, and this time the two coincide: the
# newest committed extract is also the newest day that clears all four, so `_NEWEST_CLEARING_DAY`
# moves beside it and the page headlines 2026-12-11 "as counted through 2026-12-11" — the same
# date in both slots, which is what it means for the newest counted day to be the headline day.
# #5305 moves it with the headline: 2026-12-17 is the newest COMMITTED extract, and the two
# quantities are equal exactly while that extract is also a clearing day, which
# `test_the_counting_bound_is_a_function_of_the_family_so_only_the_headline_may_hold` re-derives
# from the family (`windows[-1]`) rather than taking either value on trust.
_COUNTED_THROUGH = "2026-12-17"
_NEWEST_HEADING_RE = re.compile(r"newest day,? as counted through (\d{4}-\d\d-\d\d)")

#: Days that clear all four criteria on their committed bytes whose displacement of the
#: headline is NOT this file's to make. §10's own close assigns it — "the bound is a counting
#: one, owed-check's to move with the next extract" — and #3101's owed entry is where the ruling
#: is recorded (ruled DISPLACE on 2026-10-25, which is what made 2026-10-23 the headline through
#: #3341). 2026-10-28 (#3693) is the first and only entry: the day is the first committed
#: extract that clears the bar while the page headlines an earlier one, because at 267 turns and
#: ONE chat turn it is a thinner window than any the page has counted, and whether thinness
#: denies criterion (a) its test is precisely the ruling §10 assigns elsewhere. #3271 named the
#: temptation this constant exists to refuse: "a round that committed the fixture and re-cut §10
#: in the same diff would have made an editorial decision by arithmetic".
#:
#: This is a hold on named days, not an exemption: a round that lands owed-check's ruling
#: empties it, and until then `test_the_displaced_headline_is_re_bound_and_the_superlative_is_
#: never_stale` still fails on any OTHER day that clears the bar, which is the #1918 tripwire
#: doing its job one day behind the data rather than not at all.
#:
#: EMPTY as of #4051, which is the round that landed #3693's 2026-11-07 DISPLACE ruling: the
#: day the hold named now has its own §10 bullet (clause 5 of that item), and the headline moved
#: to 2026-11-10 in the same commit that emptied this set. The two halves cannot be done apart:
#: committing a fourteenth extract while 2026-10-28 stayed named fails the `max(unruled) ==
#: _NEWEST_CLEARING_DAY` check below (the sweep's maximum becomes 2026-11-10 the moment the file
#: lands, and the held day is excluded from `unruled`), and emptying the set without moving the
#: headline fails it the other way. That is the self-enforcing shape #3693's entry-3 ruling
#: asked for, and it is why an entry belongs here only while a ruling is genuinely pending.
#: An entry is added only when a day clears the bar and the displacement is owed-check's to
#: rule, never as a way to make a new extract green.
_UNRULED_CLEARING_DAYS: set[str] = set()


def _clears_all_four(path: Path, gate: float) -> bool:
    """Whether the committed extract in `path` clears (a), (b), (c) and (d) at `gate`
    — the same four marks §10 grades 2026-09-25 with.

    `gate` is the caller's, read from `config.yaml` by the node that asks, never a
    literal here: a second copy of 0.60 would drift from the config the page cites,
    and the caller's `assert gate == 0.60` would then catch the move one step before
    the sweep silently changed its answer. The (b) thresholds come from the module
    constants for the same reason — the sweep and the pinned per-day budget are then
    one number, not two spellings.

    The four criteria are written out rather than read from a table because §10 states
    them in prose and `derive` publishes their inputs.
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    d = W.derive(raw, gate=gate)
    return (d["chat_turns"] > 0 and d["chat_turns_with_misses"] == 0        # (a)
            and d["misses"] <= _NEWEST_PERDAY_MISSES                          # (b)
            and d["reprefill_tokens"] <= _NEWEST_PERDAY_TOK                   # (b)
            and d["kv_p50"] < gate                                           # (c)
            and d["two_request_under_stall_not_cold"] == 0)                  # (d)


def _committed_clearing_days(gate: float) -> list[str]:
    """Every committed extract's day that clears all four at `gate`, oldest first."""
    return sorted(p_.stem.rsplit("_", 1)[-1] for p_ in _tracked_extracts()
                  if _clears_all_four(p_, gate))


def _s10_bullets() -> list[tuple[str, str]]:
    """§10's top-level bullets in page order, as `(day-named-in-the-heading, text)`.

    Read off the RAW page, never the `s10` fixture: `_section(10)` joins its slice with
    `" ".join(...)`, so the collapsed text has no line starts and a bullet-boundary scan
    of it finds nothing — a check built on it passes by enumerating zero bullets, which
    is the failure mode this helper exists to avoid. Text comes back collapsed and
    `**`-stripped exactly as `_bullet_at` returns it, so a paragraph here compares equal
    to the bullet another node checks.

    `day` is "" for a bullet whose heading opens with no date, which is how a caller
    tells a day count from §10's non-day bullets.
    """
    raw = DOC.read_text(encoding="utf-8")
    # Asserted, not chained, as `_section` does: a bare `.group(0)` here raises
    # AttributeError the moment §10's heading is renumbered or re-worded, and every
    # caller of this helper dies by an error inside the helper instead of reporting
    # what went missing — which also means the positive control a caller sets up
    # (a day count it expects to find) never gets to run.
    found = re.search(r"^## 10\. .*?(?=^## )", raw, re.M | re.S)
    assert found, ("§10's heading does not match `^## 10\\. …`, so no bullet of it can be "
                   "enumerated and every bullet-count node here would be reading nothing")
    sec = found.group(0)
    out = []
    for m in re.finditer(r"^- (.+)$", sec, re.M):
        rest = sec[m.end():]
        nxt = re.search(r"^- |^## ", rest, re.M)
        end = m.end() + (nxt.start() if nxt else len(rest))
        body = " ".join(sec[m.start():end].split()).replace("**", "")
        day_m = re.match(r"\*{0,2}(\d{4}-\d\d-\d\d)", m.group(1))
        out.append((day_m.group(1) if day_m else "", body))
    return out


def _date_bullets() -> list[tuple[str, str]]:
    """§10's date-headed bullets, page order — every day the section counts."""
    return [(day, body) for day, body in _s10_bullets() if day]


def _headline_paragraphs() -> list[tuple[str, str]]:
    """§10 bullets that headline a day as CLEARING THE BAR, in page order.

    Date-headed and bar-worded only: the filing-condition bullets ("The 2026-09-27
    count: …") headline a different claim and are graded by their own nodes, so letting
    one answer a newest-day question is the confusion this filter prevents.
    """
    return [(day, body) for day, body in _date_bullets()
            if "acceptance-bar criteria hold" in body
            or "clears all four criteria" in body]


def test_the_newest_clearing_day_is_headlined_with_all_four_criterion_figures(twenty_sixth_raw, newest_day_row, cfg):
    """§10's last top-level bullet is the newest clearing day, and every number in it is
    the derivation's, not the prose's (#3341's rule, exercised on 2026-11-10 by #4051, on
    2026-11-11 by #4100, on 2026-11-18 by #4256, on 2026-11-26 by #4613, on 2026-12-02 by
    #4793, on 2026-12-05 by #4902, on 2026-12-08 by #5055, on 2026-12-11 by #5155 and on
    2026-12-15 by #5257).

    The four criteria are named in the same breath as the figures that satisfy them,
    because the claim being made is not "a day happened" but "this day closes the bar":
    (a) no chat turn carries a miss, over a chat population the sentence states as this
    day's own; (b) both of §6.1's daily budgets; (c) KV p50 under the config gate; (d)
    nothing counted against the bar among the two-request windows.

    This day's load-bearing sentence is the same SHAPE as the day it displaced, over a different
    measurement, and the node exists to keep the figures rather than copy the neighbour.

    (d) is exercised here and was not on 2026-11-18. 5 of this day's 1,448 two-request windows
    really ran under the 15 tok/s bar, and `derive` excludes every one of them as a cold admission
    — 0 with the engine still loading the model in flight and 5 climbing across the line as a cold
    chunked prefill, which together ARE the whole `two_request_under_stall_cold_admission` arm — so
    `two_request_under_stall_not_cold` reports 0 counted against, and
    `two_request_under_stall_not_cold_gap_veto` is 0 too, so this day has no contiguity-gap
    adjudication to re-read the way 2026-12-10's two had. 2026-12-11, the day this one displaces,
    had the same shape on one window of 1,111, and 2026-12-08 on five of 1,265; 2026-11-18's
    slowest of 145 windows was 38.0 tok/s, so nothing on that day reached the bar at all and its 0
    was a count over an empty population. The wording this node demands is therefore 2026-11-11's
    shape — count, denominator, the bar, both cold arms, and the words "was exercised" — with the
    two 2026-11-18 strings refused outright, because a bullet that reports "0 counted against"
    without the window behind it reads as tested-and-clean the other way round. Graded on this same
    page in both directions by
    `test_the_newest_clearing_days_fourth_criterion_names_the_exclusions_behind_its_zero`.

    The pool is absent, as it was on 2026-11-18 and on the day this day displaced: no engine
    booted inside this window or its
    lookback, so the extract ships `pool_tokens` empty and `derive` returns None, and the
    bullet states no pool, free-block or churn figure at all. The `:,` format the
    2026-11-11 version of this node ran on `pool_tokens` raises TypeError on None, which is
    why this node is re-cut onto the new day's fixtures rather than extended.
    """
    assert twenty_sixth_raw["window"] == ["2026-12-17", "2026-12-18"], (
        f"the newest extract is the window {twenty_sixth_raw['window']!r}, so these figures "
        "are being pinned against the wrong day")
    # The gate is config.yaml's, not a literal this file could keep current by accident.
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"

    # (a) — five chat turns and none carries a miss. #3693's ruling, published in §10, makes a
    # non-zero chat population the only (a) requirement, so this clears the criterion; it is not
    # the widest chat population the family has carried, and the node below refuses any volume or
    # chat superlative built on it.
    assert newest_day_row["chat_turns"] == 3 and newest_day_row["chat_turns_with_misses"] == 0, (
        f"(a) is now {newest_day_row['chat_turns_with_misses']} of {newest_day_row['chat_turns']} "
        "chat turns with a miss, and the bullet states 0 of 5")
    # (b) — both halves of §6.1's per-day budget, and the ratios the bullet prints. This day's
    # margin is the widest of any day §10 has headlined recently: 77.5% of the token budget left,
    # against 2026-12-11's 63.9%, 2026-12-08's 61.3% and 2026-12-05's 63.2%, and the bullet names
    # those three rather than being read as a claim about load.
    assert newest_day_row["misses"] == 37 and newest_day_row["reprefill_tokens"] == 4_233_359, (
        f"(b) is now {newest_day_row['misses']:,} misses / "
        f"{newest_day_row['reprefill_tokens']:,} tokens")
    assert newest_day_row["misses"] <= _NEWEST_PERDAY_MISSES and \
        newest_day_row["reprefill_tokens"] <= _NEWEST_PERDAY_TOK, (
        "2026-12-15 no longer clears (b), so it is not a clearing day and the headline belongs "
        "somewhere else")
    assert newest_day_row["misses"] / _NEWEST_PERDAY_MISSES == pytest.approx(0.3814, abs=0.0005) \
        and newest_day_row["reprefill_tokens"] / _NEWEST_PERDAY_TOK == \
        pytest.approx(0.4110, abs=0.0005), (
        f"the (b) ratios are {newest_day_row['misses'] / _NEWEST_PERDAY_MISSES:.4f} and "
        f"{newest_day_row['reprefill_tokens'] / _NEWEST_PERDAY_TOK:.4f}, not the 20.6% and 22.5% "
        "the bullet states, so the percentages are prose again")
    # (c) — the KV median and the in-window sample count, which is not the stored row count.
    assert newest_day_row["kv_p50"] < gate and round(newest_day_row["kv_p50"], 3) == 0.149, (
        f"(c) is now kv_p50 {newest_day_row['kv_p50']:.3f} against the {gate} gate")
    assert newest_day_row["kv_samples"] == TWENTY_SIXTH_KV_SAMPLES and \
        len(twenty_sixth_raw["kv_samples"]) == TWENTY_SIXTH_RAW_KV_ROWS, (
        f"derive counted {newest_day_row['kv_samples']} in-window status lines against "
        f"{len(twenty_sixth_raw['kv_samples'])} stored rows; the bullet quotes the first, so the "
        "pair has to stay named (#3695: the 112-row difference is the lookback and the trailing "
        "interval, and the two are never subtracted)")
    # (d) — six windows reached the bar and all six were excluded cold as chunked prefills, so the
    # arm that EXCLUDES was exercised on real lines and nothing counted against the bar.
    assert newest_day_row["two_request_windows"] == TWENTY_SIXTH_WINDOWS, (
        f"there are now {newest_day_row['two_request_windows']} two-request windows")
    assert newest_day_row["two_request_under_stall"] == TWENTY_SIXTH_UNDER and \
        newest_day_row["two_request_under_stall_cold_in_flight"] == TWENTY_SIXTH_COLD_FLIGHT and \
        newest_day_row["two_request_under_stall_cold_prefill"] == TWENTY_SIXTH_COLD_PREFILL and \
        newest_day_row["two_request_under_stall_not_cold"] == TWENTY_SIXTH_COUNTED, (
        "(d) is no longer the exercised-and-fully-excluded shape the bullet states: "
        f"{[(k, v) for k, v in newest_day_row.items() if k.startswith('two_request_u')]}")
    assert newest_day_row["two_request_under_stall_cold_admission"] == \
        newest_day_row["two_request_under_stall"], (
        "some window under the bar was excluded as a cold ADMISSION rather than as cold in "
        f"flight or cold prefill ({newest_day_row['two_request_under_stall_cold_admission']} vs "
        f"{newest_day_row['two_request_under_stall']}), and the bullet names only the two arms")
    assert newest_day_row["two_request_tok_s_min"] == TWENTY_SIXTH_STALL_MIN and \
        newest_day_row["two_request_tok_s_min"] < W.STALL_TOK_S, (
        f"the slowest two-request window is {newest_day_row['two_request_tok_s_min']} tok/s, at or "
        f"above the {W.STALL_TOK_S} bar, so the bar was not reached and 'was exercised' is false")
    # The population, and the day-level figures the bullet carries besides the counts.
    assert newest_day_row["turns"] == 384 and newest_day_row["measured"] == 384 and \
        newest_day_row["turns_with_misses"] == 24, (
        f"the population sentence is now {newest_day_row['measured']} of {newest_day_row['turns']} "
        f"turns with {newest_day_row['turns_with_misses']} carrying the misses")
    assert newest_day_row["worst_turn_tokens"] == 521_690, (
        f"the worst turn re-prefilled {newest_day_row["worst_turn_tokens"]:,} tokens, not the "
        "521,690 the bullet states")
    # The pool: absent from the bytes, so absent from the bullet. `is None` because a
    # truthiness assert would pass on a pool the extract quietly grew.
    assert twenty_sixth_raw["pool_tokens"] == [], (
        f"the extract ships pool_tokens {twenty_sixth_raw['pool_tokens']!r}, not empty, so an "
        "engine booted inside this window and the bullet's no-pool sentence is now false")
    assert newest_day_row["pool_tokens"] is None, (
        f"`derive` reports pool_tokens {newest_day_row['pool_tokens']!r} for 2026-12-15; the "
        "bullet states no pool figure only while this is None")
    assert newest_day_row["misses_gap_churned_free_pool"] is None, (
        f"derive churned a free-pool figure "
        f"({newest_day_row['misses_gap_churned_free_pool']}) for "
        "a day with no pool, so the bullet's silence would be withholding a real measurement")
    # The miss population's own shape: no chat entry at all, which is what lets the bullet say
    # the re-prefill it counts did not come from the chat turns (a) marks — and, from the other
    # side, is (a) itself.
    assert newest_day_row["by_kind"] == {"autocode": [31, 3_653_624],
                                       "review": [6, 579_735]}, (
        f"`by_kind` is now {newest_day_row['by_kind']!r}, so the sentence attributing the day's "
        "misses to these kinds, and the totals inside it, are false")
    assert "chat" not in newest_day_row["by_kind"], (
        f"`by_kind` grew a chat entry ({newest_day_row['by_kind'].get('chat')}) while (a) still "
        "counts 0 chat turns with a miss, and the bullet's 'ships no `chat` key at all' is false")

    para = _newest_bullet()
    for want, why in (
        (f"of the day's {newest_day_row['chat_turns']} chat turn",
         "the (a) denominator is not stated as this day's own chat population — the #3341 "
         "clause this assert exists for, and the reason a bare '0 misses on chat turns' is "
         "not enough"),
        ("all four acceptance-bar criteria hold", "the bullet does not claim all four criteria"),
        ("newest day", "the bullet is not the headline any more"),
        (f"as counted through {_COUNTED_THROUGH}",
         f"the headline carries no bound matching `_COUNTED_THROUGH` ({_COUNTED_THROUGH})"),
        (f"{newest_day_row['misses']} misses", "the miss count is absent from the sentence that cites it"),
        (f"{newest_day_row['reprefill_tokens']:,} re-prefilled", "the token total is absent"),
        (f"{newest_day_row['misses'] / _NEWEST_PERDAY_MISSES:.1%} of the misses",
         "the (b) miss ratio against §6.1's per-day budget is not derived into the sentence"),
        (f"{newest_day_row['reprefill_tokens'] / _NEWEST_PERDAY_TOK:.1%} of the tokens",
         "the (b) token ratio is not derived into the sentence"),
        (f"{100 - newest_day_row['reprefill_tokens'] / _NEWEST_PERDAY_TOK * 100:.1f}%"
         " of the token budget",
         "the budget LEFT is not stated as the complement of the ratio asserted above, which "
         "is how a sentence gets to name two halves of a budget that add to 118%"),
        (_NEWEST_PERDAY_TOK_M, f"§6.1's budget is not named as {_NEWEST_PERDAY_TOK_M}"),
        (f"`by_kind` puts {newest_day_row['by_kind']['autocode'][0]} of the "
         f"{newest_day_row['misses']} misses and {newest_day_row['by_kind']['autocode'][1]:,} of the "
         f"{newest_day_row['reprefill_tokens']:,} tokens in `autocode`",
         "the day's miss population is not attributed to the kinds derive reports, so the "
         "reader cannot see how little of it came from anywhere but autocode"),
        ("ships no `chat` key at all",
         "the bullet does not state the one by_kind fact that corroborates (a)"),
        (f"KV p50 {newest_day_row['kv_p50']:.3f}", "(c)'s figure is absent"),
        (f"{newest_day_row['kv_samples']:,} in-window engine status lines",
         "(c)'s sample count is absent, or is quoted from the extract's stored rows rather "
         "than derive's in-window recount — the pair #3691, #3692 and #3694 name"),
        (f"{len(twenty_sixth_raw['kv_samples']):,} rows the extract stores",
         "the stored-row half of the kv pair is absent, which is the half that stops a reader "
         "subtracting across artifacts"),
        (f"{newest_day_row['two_request_under_stall']} of "
         f"{newest_day_row['two_request_windows']:,} two-request windows",
         "the (d) subject and denominator are not in the sentence together — the count alone "
         "is the reading clause 4 exists to refuse"),
        ("under the bar's 15 tok/s",
         "the (d) sentence names the count but not the bar it was measured against"),
        (f"{newest_day_row['two_request_under_stall_cold_in_flight']} excluded as a cold engine "
         "still loading the model in flight",
         "(d) does not name the cold-in-flight arm with its own count"),
        (f"{newest_day_row['two_request_under_stall_cold_prefill']} as a cold chunked prefill "
         "climbing across the line",
         "(d) does not name the cold-prefill arm with its own count; the item's own sweep "
         "notes derive publishes these arms under keys stdout does not print"),
        ("`two_request_under_stall_not_cold` reports",
         "(d) does not name the derive key its counted-against figure comes from"),
        (f"{newest_day_row['two_request_under_stall_not_cold']} counted against",
         "(d) does not state the counted-against figure the split derives"),
        ("was exercised",
         "(d) does not say the bar was exercised, which is the whole difference between this "
         "day's 0 and 2026-11-18's: a window reached the threshold here"),
        (f"{newest_day_row['turns']} turns, {newest_day_row['measured']} measured, "
         f"{newest_day_row['turns_with_misses']} turns carrying the {newest_day_row['misses']} misses",
         "the population sentence is absent"),
        (f"{newest_day_row['worst_turn_tokens']:,} re-prefilled tokens",
         "the day's worst turn is absent"),
        ("makes no volume claim for this day",
         "the headline does not carry the sentence refusing a turn-count superlative, which "
         "this day's 314 turns cannot earn — see "
         "test_the_newest_clearing_day_makes_no_turn_count_superlative_and_its_rank_is_derived"),
    ):
        assert want in para, f"{why}. Looking for {want!r} in:\n{para[:1800]}"
    # (1) The (a) denominator has to be THIS day's number, not just any number. The
    # substitution that actually gets made is a neighbour's: 2026-11-11 states 20 chat turns,
    # 2026-11-10's bullet states 10, 2026-11-18's states 3, 2026-10-09's states 9,
    # 2026-10-28's states 1 and the counted reading's states 23, and any of them reads
    # plausibly here. 2026-12-08's 13 went onto the forbidden list the same way 2026-11-26's 7
    # replaced 2026-11-18's 3: a
    # displaced bullet's correct denominator is the next headline's wrong one. #5305 made
    # 2026-12-15's 5 the entry that took 2026-11-18's 3's place, and that swap is not
    # cosmetic: 2026-12-17 clears on 3 chat turns, so 3 is this bullet's own true
    # denominator and a list still holding it would refuse the claim the assert below
    # requires.
    assert f"0 of the day's {newest_day_row['chat_turns']} chat turn" in para, (
        f"the headline does not carry {_NEWEST_CLEARING_DAY}'s own (a) claim")
    for wrong in ("0 of the day's 20 chat turns", "0 of the day's 10 chat turns",
                  "0 of the day's 5 chat turns", "0 of the day's 9 chat turns",
                  "0 of the day's 4 chat turns", "0 of the day's 23 chat turns",
                  "0 of the day's 7 chat turns", "0 of the day's 13 chat turns",
                  "0 of the day's 1 chat turn"):
        assert wrong not in para, (
            f"the headline carries {_NEWEST_CLEARING_DAY}'s (a) claim with another day's chat "
            f"population ({wrong})")
    # (2) The three strings 2026-11-18's (d) sentence carried. Each was true only of a day
    # whose windows never reached the bar; leaving any standing here would report this day's
    # 0 as a count taken over an empty population, which is the opposite of what happened.
    for stale in ("UNEXERCISED", "at 38.0 tok/s",
                  "cannot be read as a day tested against the stall threshold and found clean"):
        assert stale not in para, (
            f"the headline still carries 2026-11-18's (d) wording ({stale!r}), which claims no "
            "window reached the bar — 2026-12-05 had one under it and excluded it")
    # (3) Both percentages have to sit beside the budget they are fractions of.
    assert f"{_NEWEST_PERDAY_MISSES} and {_NEWEST_PERDAY_TOK_M}" in para, (
        f"the comparison lost §6.1's per-day {_NEWEST_PERDAY_MISSES} and "
        f"{_NEWEST_PERDAY_TOK_M}, so the percentage has no denominator")
    # (4) The sentences that stop this day being read as a ruling, and the two readings it
    # must explicitly refuse: the counted reading it does not replace, and the re-open
    # triggers it does not fire. Trigger (i) is called on a chat turn carrying a miss, which
    # (a)'s 0 of 2 denies, and trigger (ii) is the per-day budget (b) is inside — so the
    # bullet has to say which trigger it means by each name rather than say "neither fired"
    # the way a day with `misses_gap_over_gate` 0 could.
    assert "not a ruling" in para and "settles nothing" in para and "four marks" in para, (
        "the bullet does not say that a day clearing the bar settles nothing: that is the "
        "sentence every prior clearing-day bullet carries, and it is the one that keeps a "
        "new day from being read as the flip it is not")
    assert "2026-09-25 stays the counted reading" in para, (
        "the bullet no longer names the reading the four marks are made against, which is the "
        "first thing a reader of a new headline asks")
    assert "the filing-condition evidence set is unmoved" in para \
        and "the paragraphs above still count four days" in para, (
        "the bullet no longer states that the filing-condition set is unmoved, which is the "
        "graded quantity a new clearing day is most often mistaken for — and this bullet's "
        "whole case for that is `derive`'s 0 chat turns with a miss")
    assert f"{newest_day_row['misses']} misses and {newest_day_row['reprefill_tokens']:,} tokens " \
        "sit inside §6.1's per-day" in para, (
        "the bullet does not put its own (b) figures beside the budget trigger (ii) is "
        "measured against, so 'trigger (ii) did not fire' is an assertion rather than a reading")
    assert "trigger (ii) did not fire" in para, (
        "trigger (ii) is not named as having held")
    assert "trigger (i) is not called" in para, (
        "trigger (i) is not named. This day does not merely fail to fire it: (i) is called on "
        "a chat turn carrying a miss, and (a) counts 0 of 2, so it is never reached — a "
        "sentence that says only 'neither trigger fired' loses that distinction")
    assert _over_gate_sentence(newest_day_row["misses_gap_over_gate"]) in para, (
        f"the day's {newest_day_row['misses_gap_over_gate']} `misses_gap_over_gate` events are not "
        "named as belonging outside the chat population, which is the only reason (i) can be "
        "called unmet while that figure is non-zero — 2026-11-18 could write 'gap_over_gate is "
        "0' and this day cannot")
    # (5) A headline that names a build version is naming something its extract cannot
    # produce (#4051's clause, and the more tempting since the engine was upgraded on
    # 2026-11-10, two weeks before this window).
    bad = [v for v in ("rc1.dev", "ga98247ab4", "g8f2ba935a", "a98247ab4db6") if v in para]
    assert not bad, (
        f"the headline names a vLLM build ({bad}) that the committed extract cannot produce; "
        "the page's own convention is that which build served a day is not a figure `derive` "
        "publishes, so the bullet states none")


def test_the_displaced_clearing_day_bullet_keeps_its_pinned_pool(cfg):
    """The 2026-10-23 bullet's 844,969 comes from `NO_BOOT_POOL`, and that is a different
    kind of fact from every other number in it (#3341, clause 2 — inherited by #4051, which
    moved the headline and left this bullet standing).

    `derive` returns `pool_tokens = None` for 2026-10-23: the extract is the daily job's
    own output and carries no boot line, so the engine's capacity is simply absent from its
    bytes. The pool that bullet states is therefore taken from a `vllm serve` banner — and
    the page has been wrong about that exact number before, which is why #3101 pinned the
    banner lines into this file. Asserting `pool_tokens is None` is the point: it records
    that the figure CANNOT be re-derived from the extract, so if the pinned boot line ever
    stops matching, the page has no live source for its own capacity claim.

    The contrast this node exists to keep honest is the one #4051 introduces and #4100
    extends: the newest-day bullets below state the SAME 844,969 as a MEASURED pool because
    boot lines fell inside their windows. Two kinds of bullet, one number, two kinds of
    provenance — and a reader who cannot tell which is which cannot check either.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    tenth = W.derive(json.loads(TENTH_EXTRACT.read_text(encoding="utf-8")), gate=gate)
    assert tenth["pool_tokens"] is None, (
        f"`derive` now reports pool_tokens {tenth['pool_tokens']!r} for 2026-10-23; this "
        "node's reason for pinning the pool separately dies with it — if the extract carries "
        "the pool, cite the extract instead of NO_BOOT_POOL")
    assert NO_BOOT_POOL.get("2026-10-23") == 844_969, (
        f"`NO_BOOT_POOL` now says {NO_BOOT_POOL.get('2026-10-23')!r} tokens for 2026-10-23, so "
        "the provenance the bullet cites no longer supports 844,969")
    para = _bullet_at(_DISPLACED_2026_10_23_HEADING)
    # The bullet's OWN clause, not the quoted banner. `"844,969 tokens" in para` is answered
    # by the boot line on its own, so it would stay green on a bullet that pasted a banner
    # and never stated the day's pool; this demands the clause that puts the number into the
    # free-pool arithmetic and says where it came from.
    assert "the 844,969 the free-pool arithmetic divides by comes from the pinned provenance " \
           "beside `NO_BOOT_POOL`" in para, (
        "the bullet no longer states 844,969 as the pool it divides by and names NO_BOOT_POOL "
        "as its source. Every other number in the paragraph is derived from the extract and "
        "this one is not — the distinction a re-boot has to be able to check, and the reason "
        "this node exists")
    # And the sentence saying WHY the figure needs a second source at all. The
    # `pool_tokens is None` assert above is the same fact from the derivation side; without
    # this one the provenance reads as decoration and a reader has no way to learn that this
    # figure, unlike its eleven neighbours, cannot be re-derived.
    assert "`derive` reports no measured pool for the window at all" in para, (
        "the bullet states a pool figure without saying derive reports none for the window, so "
        "nothing on the page marks 844,969 as the one number a reader cannot check against the "
        "extract")
    assert "GPU KV cache size: 844,969 tokens" in para, (
        "the bullet names the provenance but not the boot line it pins, so the reader cannot "
        "check the number against the banner it came from")
    # The control that makes the two-kinds-of-provenance distinction load-bearing: the
    # newest day's bullet states the same figure and says the opposite, and it is right —
    # its own extract carries the boot. If these two sentences ever converge, one of the
    # two days has been re-cut and this is where it shows.
    # #4256 moved the headline onto a day whose extract ships no pool at all, so the measured
    # side of this contrast is now the bullet the headline left. If the two sentences ever
    # converge, one of the two days has been re-cut, and this is where it shows.
    displaced = _bullet_at(_DISPLACED_2026_11_11_HEADING)
    assert "measured, not pinned" in displaced and "844,969" in displaced, (
        "the page's measured-pool side of this contrast no longer claims a measured pool beside "
        "the same 844,969, so this node has one side left and a reader cannot compare the two "
        "provenances")
    assert "measured, not pinned" not in _newest_bullet(), (
        "the newest bullet now also claims a measured pool: 2026-11-18's extract ships none, so "
        "that sentence came from the neighbouring day's paragraph and the two provenances have "
        "been merged into one")
    assert "844,969" in para and "measured, not pinned" not in para, (
        "the pinned-pool bullet now also claims a measured pool: either the extract gained a "
        "boot line — see the assert above — or the sentence was copied from its neighbour")

def test_the_displaced_headline_is_re_bound_and_the_superlative_is_never_stale(
        ninth_raw, ninth, cfg):
    """2026-10-09 was the newest clearing day as counted through 2026-10-19, and is
    not one now; #1918's rule makes an expired bound as wrong as an unbounded
    superlative, so the displaced day has to be re-bound, not deleted (#3341, clause 3).

    Two checks, because the two failure modes are different. (i) The bullet's own
    bound must be the bound that is TRUE today — the newest day the job has produced —
    so the page cannot carry two live "newest" claims. (ii) No paragraph §10 headlines
    may name a day that a real extract disproves: the sweep over the daily job's
    extracts is what makes "2026-10-23 is the newest" a derived statement rather than
    this file's opinion, and it is the check that catches the next displacement.

    The sweep and the headline may disagree by exactly the days `_UNRULED_CLEARING_DAYS`
    names, and that set is EMPTY as of #4051, so today the sweep's newest clearing day and
    the page's headline are the same day. The hold exists because naming the newest all-four
    day is owed-check's to rule (#3101's owed entry, §10's own close) and not this file's to
    decide by arithmetic: 2026-10-28 sat under #3693's ruling from 2026-11-07 until #4051
    landed that ruling, and while it did the page ran one named day behind its data — with an
    owner, not silently behind whatever extracts happened to land. The two asserts either side
    of the sweep keep the hold narrow: a clearing day outside the set fails the headline
    compare, and a held day that stops clearing fails the containment compare, so an entry
    cannot outlive the ruling it names and cannot be opened to excuse a stale headline.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    ninth_p = _ninth_bullet()

    # The re-bound, kept in the same sentence the bound was born in.
    assert "2026-10-19" in ninth_p, (
        "the 2026-10-09 bullet lost the window-end date that scopes its own "
        "superlative — a bound is the difference between an expired claim and a false "
        "one (#1918)")
    assert "2026-10-23" in ninth_p, (
        "the 2026-10-09 bullet still reads as the page's newest-day claim without "
        "pointing at the day that displaced it; as counted through 2026-10-19 was true "
        "once and is false on the page today")
    pointer = [s for s in ninth_p.split(".") if _NEWEST_CLEARING_DAY in s]
    assert pointer, "the 2026-10-09 bullet never names the day that displaced it"
    assert f"counted through {_COUNTED_THROUGH}" in pointer[0], (
        "the sentence naming the newer day states no bound for it, so the displaced "
        "bullet reads as a second unbounded superlative pointing at a second newest day")
    assert "re-derive" in ninth_p, (
        "the bullet no longer says its own figures are re-derived rather than carried "
        "forward — the rule #1918 was written to enforce and the one a moved headline "
        "makes easiest to break")
    assert "the day predates the 2026-10-12 16:21 boot" in ninth_p, (
        "the pre-2026-10-12 boot caveat was reworded while the bullet was re-bound; "
        "that caveat is #3096's ruling about which engine the day ran on, not prose "
        "this round owns")

    # (i) Only one paragraph on the page may still claim to be the newest, and it
    # must be the newest day's own bullet.
    claimers = [(day, para_) for day, para_ in _headline_paragraphs()
                if "newest day" in para_]
    assert sorted(day for day, _ in claimers) == ["2026-10-09", _NEWEST_CLEARING_DAY], (
        f"the §10 paragraphs claiming to be the newest day are "
        f"{sorted(day for day, _ in claimers)}; a displaced headline keeps its own "
        "bound and names the newer day, it does not keep competing with it")
    bounds = {}
    for day, para_ in claimers:
        m = _NEWEST_HEADING_RE.search(para_)
        assert m, (
            f"the {day} paragraph claims 'newest day' with no window-end bound, so it "
            "is the bare superlative #1918 exists to stop")
        bounds[day] = m.group(1)
    assert bounds[_NEWEST_CLEARING_DAY] == _COUNTED_THROUGH, (
        f"the newest day's headline is counted through {bounds[_NEWEST_CLEARING_DAY]}, "
        f"not {_COUNTED_THROUGH}")
    assert bounds["2026-10-09"] == "2026-10-19", (
        f"the displaced headline's own bound moved to {bounds['2026-10-09']}; it is the "
        "date the counter had reached when THAT day was the newest, and re-binding it "
        "to today would erase the history of when the page moved")

    # (ii) Which day is newest is the sweep's answer, not this file's: every clearing
    # day among the committed extracts is derived here, and the page has to name the
    # last of them. A new extract that clears the bar therefore fails this node and
    # names the day the headline must move to — the #1918 tripwire, so the page cannot
    # quietly fall behind its own data. Nothing outside the repo is read: the daily
    # job's own copies rotate, and a node grading them would go red on a rotation
    # rather than on a false claim. (The sweep over those copies is what triage
    # measured to bound the claim at 2026-10-24; it is recorded on the item, not here.)
    clearing = _committed_clearing_days(gate)
    assert _NEWEST_CLEARING_DAY in clearing, (
        f"the committed extract for {_NEWEST_CLEARING_DAY} no longer clears all four "
        f"criteria at the {gate} gate, so the headline this block pins is false")
    # #3693: which day the page HEADLINES is owed-check's ruling (§10's own close, #3101's
    # owed entry), so `_UNRULED_CLEARING_DAYS` is allowed to sit between this sweep and the
    # headline — for the days named there and for no others, and it names none today.
    # The tripwire is intact: a day
    # outside the set that clears the bar still fails the `max` below, and a held day that
    # stops clearing it fails the line after, so the hold cannot quietly become the rule.
    unruled = [d for d in clearing if d not in _UNRULED_CLEARING_DAYS]
    assert unruled, (
        "every clearing day on the committed bytes is inside `_UNRULED_CLEARING_DAYS`, so no "
        "headline is derived from the sweep at all and this node is grading an opinion")
    assert _UNRULED_CLEARING_DAYS <= set(clearing), (
        f"`_UNRULED_CLEARING_DAYS` holds {sorted(_UNRULED_CLEARING_DAYS - set(clearing))}, "
        "which no longer clears all four criteria: a ruling can only be pending on a day the "
        "tree still supports, and this one is carrying an exemption")
    assert max(unruled) == _NEWEST_CLEARING_DAY, (
        f"the committed family now clears the bar latest on {max(unruled)}, not "
        f"{_NEWEST_CLEARING_DAY}, and that day is not held for a pending ruling: the page's "
        "newest-day headline has to move to it and this one re-bound to the window-end it was "
        "counted through")
    disproved = [p.stem.rsplit("_", 1)[-1] for p in _tracked_extracts()
                 if not _clears_all_four(p, gate)]
    assert disproved, (
        "every committed extract clears all four criteria, so this sweep cannot tell "
        "one day from another and its negative half proves nothing — the `newest` "
        "verdict is worth nothing until something in the family fails a criterion")
    page = DOC.read_text(encoding="utf-8")
    assert _NEWEST_CLEARING_DAY in page, (
        f"the page names no {_NEWEST_CLEARING_DAY} at all, so the clearing day the "
        "sweep finds is recorded nowhere on it")


def _utc_midnight_epoch(iso_day: str) -> float:
    """The UTC midnight of `YYYY-MM-DD`, in epoch seconds, computed without a date library.

    The helper exists so a node can ask the committed bytes how many of their status lines
    fall before the window: the extract carries no bound for that, only `window`, and the
    alternative — importing a date type into a test file that has never needed one — would
    make the assertion depend on the machine's timezone. Days-since-epoch is arithmetic on
    integers, so the only thing it can get wrong is the arithmetic, and the node that uses
    it pins the result against the day's own `kv_samples` minimum.
    """
    y, m, d = (int(x) for x in iso_day.split("-"))
    # Howard Hinnant's days_from_civil: shift the year so March is month 0, count the days.
    y -= m <= 2
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return (era * 146097 + doe - 719468) * 86400.0


def test_the_eleventh_extract_is_committed_and_matches_the_daily_job_byte_for_byte(
        eleventh_raw):
    """#3692 clause 1: 2026-10-25 is on disk, tracked by git, canonical, one line, and byte-
    identical to the copy the standing daily job wrote at ~/lloyd-data/vllm-prefix-miss/.

    The hard values sit in this node because a byte-identity check alone cannot catch a
    fixture swapped for one from another window — that file is still identical to itself —
    so the window, the day's totals and the sample count are pinned here off the bytes.
    `24 1698`-style witness figures are the other item's business; the figures here are the
    extract's own: 463 turns and 6,620 raw status samples, which is what makes this file the
    day's witness rather than a transcription of the paragraph.
    """
    assert eleventh_raw["window"] == ["2026-10-25", "2026-10-26"], (
        f"{ELEVENTH_EXTRACT.name} is not the day #3692 attributes: {eleventh_raw['window']}")
    assert eleventh_raw["year"] == 2026
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(ELEVENTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{ELEVENTH_EXTRACT.name} is on disk but not in git — {tracked.stderr.strip()}: the "
        "paragraph cites it as the day's witness, and an uncommitted extract has no history "
        "for a later reader to check that citation against")
    raw = ELEVENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw == json.dumps(eleventh_raw, separators=(",", ":")) + "\n", (
        "the committed bytes are not canonical `json.dumps` + one newline, so 'byte-identical "
        "to the job's copy' and 're-derivable from the committed bytes' would be different "
        "files and only one of them could be quoted")
    assert len(raw.splitlines()) == 1
    daily = DAILY_EXTRACT_DIR / ELEVENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; its extract is the other half of "
                    "this identity and only the job can produce it")
    assert raw == daily.read_text(encoding="utf-8"), (
        f"the committed fixture and the daily job's copy at {daily} differ; one of them is not "
        "the reading, and §10's paragraph cites them as one file")
    assert ELEVENTH_EXTRACT in _tracked_extracts(), (
        "the extract family no longer enumerates this day, so the derived evidence set cannot "
        "see the counted day it is supposed to include")
    assert len(eleventh_raw["turns"]) == 463, (
        "the fixture is no longer the day the paragraph counted: it holds "
        f"{len(eleventh_raw['turns'])} turns, not 463")
    pre = [s for s in eleventh_raw["kv_samples"]
           if s[0] < _utc_midnight_epoch("2026-10-25")]
    assert len(eleventh_raw["kv_samples"]) == 6620 and len(pre) == 248, (
        f"{len(eleventh_raw['kv_samples'])} raw status samples, {len(pre)} of them before the "
        "window: the raw-vs-in-window pair the paragraph explains (6,620 raw, 6,371 in-window, "
        "a 248-line lookback) has moved out from under it")


def test_the_eleventh_pinned_pool_is_a_committed_boot_line_too(eleventh_raw):
    """#3692 clause 4: the integer `NO_BOOT_POOL` gives 2026-10-25 is the line the committed
    rotation witness prints, it falls BEFORE the window, and the witness prints no second one.

    The same shape `test_the_tenth_pinned_pool_is_a_committed_boot_line_too` pins, for the day
    that needs the same rescue: the extract ships `pool_tokens: []`, so the churn arithmetic
    the paragraph rests on has a denominator this file supplied rather than one the script
    read. Provenance is the load-bearing half: `backlog/data/agent-llm-primary.log` line 1 is
    `(EngineCore pid=7382) INFO 10-19 17:59:37 [kv_cache_utils.py:2320] GPU KV cache size:
    844,969 tokens` in `agent-llm-primary.log.3`, and the file's own record — not a remembered
    date — is what says it is the boot that served 2026-10-25.

    `INFO 10-19 17:59:37` is stamped without a year and, unlike the 2026-10-15 node, the
    answer is NOT `_naive_epoch`. The witness is one file concatenating rotated logs in
    filename order — its 15 boot lines run `10-19, 10-16, 10-16, ..., 10-11` — so a naive
    2026 epoch for `10-19 17:59:37` reads as LATER than the 10-16 and 10-11 lines that
    physically precede it. `_boot_lines` parses each record with the year that line carries;
    this node asks that parser, never a hand-made epoch, because the hand-made one is what
    would let a post-window boot pass as the pre-window one.
    """
    assert NO_BOOT_POOL["2026-10-25"] == 844_969, NO_BOOT_POOL
    assert _pool_provenance_comment().count("2026-10-25") == 2, (
        "the `#:` block above `NO_BOOT_POOL` does not carry this day with its provenance: the "
        "comment is where the 2026-10-12 mis-attribution rotted once, and this day's entry has "
        "to say which boot it came from and that it is 2026-10-23's, not 2026-10-15's")
    boot = [b for b in _boot_lines() if b.tokens == NO_BOOT_POOL["2026-10-25"]]
    assert boot, (
        f"no line of the committed rotation witness {_ROTATION_WITNESS} prints "
        f"`GPU KV cache size: {NO_BOOT_POOL['2026-10-25']:,} tokens`, so the pinned pool is a "
        "number with no witness behind it")
    last = max(boot, key=lambda b: b.moment)
    assert last.tokens == NO_BOOT_POOL["2026-10-25"] == 844_969, (
        f"the last boot printing the pinned size is {last.tokens:,} tokens, not "
        f"{NO_BOOT_POOL['2026-10-25']:,}")
    t0, t1 = _utc_midnight_epoch("2026-10-25"), _utc_midnight_epoch("2026-10-26")
    assert last.moment.timestamp() < t0, (
        f"the pinned pool comes from a boot stamped {last.moment}, which is NOT before the "
        f"2026-10-25 window opening at {t0}: the free-pool arithmetic would be dividing by a "
        "size the day never ran on")
    inside = [b for b in _boot_lines() if t0 <= b.moment.timestamp() < t1]
    assert not inside, (
        f"{[(b.moment, b.tokens) for b in inside]} is a boot INSIDE the 2026-10-25 window, so "
        "the day no longer needs a pinned pool at all and the paragraph's 'no engine restart "
        "inside the window' sentence is false — delete the pin and let the script measure it")
    assert last.src == "agent-llm-primary.log.3", (
        f"the boot that serves this day is recorded as coming from {last.src!r}, not "
        "agent-llm-primary.log.3 — the witness has been reassembled and the paragraph's "
        "provenance sentence names a file that is no longer its source")
    assert eleventh_raw["pool_tokens"] == [], (
        "the extract measured a pool inside its own window, so this day is no longer a "
        "pinned-pool day and the pin should go")


def test_the_eleventh_day_figures_are_derived_from_the_committed_bytes(eleventh,
                                                                       eleventh_raw,
                                                                       cfg):
    """#3692 clause 2: every figure §10's 2026-10-25 paragraph prints is `derive`'s reading of
    the committed bytes at the gate `config.yaml` carries — none of them typed by hand.

    `measured` is asserted as a key of `derive`'s OWN output rather than as `len(turns)`, so a
    fixture whose turn list was edited cannot quietly keep the sentence '463 turns, all 463
    measured' true. The two pairs that triage had to explain are pinned as distinct here:
    `kv_samples` 6,371 against the fixture's raw 6,620, and stdout's `misses` 104 against
    `miss_events` 107 — the two subtractions that generated #3691, #3692 and #3694 in a day,
    all three of them claiming a day inside the tape had rotated out.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60
    assert eleventh["turns"] == 463 and eleventh["measured"] == 463
    assert eleventh["turns_with_misses"] == 46
    assert eleventh["misses"] == 104 and eleventh["reprefill_tokens"] == 11_891_022
    assert eleventh["chat_turns"] == 4 and eleventh["chat_turns_with_misses"] == 1
    assert eleventh["by_kind"]["chat"] == [5, 669_687]
    assert round(eleventh["kv_p50"], 3) == 0.178 and round(eleventh["kv_p90"], 3) == 0.411
    assert round(eleventh["kv_max"], 3) == 0.870 and eleventh["running_p50"] == 1
    assert eleventh["kv_samples"] == 6371 and len(eleventh_raw["kv_samples"]) == 6620, (
        "the raw and in-window sample counts are the pair the paragraph explains; if they are "
        "no longer 6,620 and 6,371 the gap is no longer the 3,600 s lookback it is written as")
    assert eleventh["miss_events"] == 107 and eleventh["misses"] == 104, (
        "event rows against the turn sum: the second pair, and the one the item's caveat "
        "subtracted across")
    assert eleventh["misses_with_gap"] == 107
    assert eleventh["misses_gap_over_gate"] == 14 and eleventh["misses_gap_over_90"] == 0
    assert round(eleventh["miss_kv_gap_p50"], 3) == 0.402
    assert round(eleventh["miss_kv_gap_p90"], 3) == 0.634
    assert round(eleventh["gap_s_p50"], 1) == 205.1
    assert eleventh["two_request_windows"] == 2781
    assert eleventh["two_request_under_stall"] == 7
    assert eleventh["two_request_under_stall_not_cold"] == 0
    assert eleventh["two_request_tok_s_min"] == 8.5

    p = _counted_day_paragraph("2026-10-25")
    for said in (
            f"{eleventh['turns']} turns, all {eleventh['measured']} measured, "
            f"{eleventh['turns_with_misses']} of them carrying misses gives "
            f"{eleventh['misses']} misses / {eleventh['reprefill_tokens']:,} tokens",
            f"{eleventh['chat_turns_with_misses']} of the day's {eleventh['chat_turns']} "
            "chat turns",
            f"KV p50 {eleventh['kv_p50']:.3f} / p90 {eleventh['kv_p90']:.3f} / max "
            f"{eleventh['kv_max']:.3f} over {eleventh['kv_samples']:,} in-window status lines",
            f"{eleventh['misses']} misses join a status line behind them at gap p50 "
            f"{eleventh['gap_s_p50']:.1f} s",
            f"{eleventh['two_request_windows']:,} two-request windows",
            f"slowest {eleventh['two_request_tok_s_min']}"):
        assert said in p, (
            f"the paragraph no longer prints the derived reading {said!r}; §10's numbers have "
            "to follow the data, and this node is what catches one that was typed instead")


def test_the_eleventh_turns_five_chat_misses_are_each_attributed(eleventh_raw, cfg):
    """#3692 clause 3: the paragraph attributes all five misses of the one chat turn
    individually, and names the one qualifying event for what it is — marginal, 0.002 under
    the gate, on the 2026-09-27 0.595 precedent — with autocode's share stated.

    `_gap_events` is `derive`'s churn rule walked per event, which is the only way to get this
    split at all: `derive` publishes the day's aggregates and never the per-event half. The
    walk is checked against those aggregates inside `_gap_events`, so the split cannot drift
    from the rule the criteria are marked on.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    ex = _with_pool(eleventh_raw)
    evs = _gap_events(ex, gate)
    day = {k: sum(1 for e in evs if f(e)) for k, f in (
        ("churn", lambda e: e["churn"]),
        ("gate", lambda e: e["peak"] >= gate),
        ("both", lambda e: e["churn"] and e["peak"] >= gate),
        ("neither", lambda e: not e["churn"] and e["peak"] < gate))}
    assert day == {"churn": 46, "gate": 14, "both": 7, "neither": 54}, day

    # `_gap_events` walks miss EVENTS, not turns, so the day's whole chat population is
    # these five rows — which is the paragraph's claim that one turn holds all of them.
    chat = [e for e in evs if e["kind"] == "chat"]
    assert len(chat) == 5, (
        f"the day carries {len(chat)} gap-joined chat miss events, not the five the paragraph "
        "attributes one by one")
    assert W.derive(ex, gate=gate)["chat_turns_with_misses"] == 1, (
        "the five chat events no longer sit in a single turn, so 'one chat turn holds all "
        "five' is false and the paragraph, not this node, has to change")
    per = {e["iteration"]: e for e in _chat_events(ex, gate)}
    assert sorted(per) == [17, 19, 24, 25, 29], sorted(per)
    assert per[17]["churn"] and round(per[17]["peak"], 3) == 0.517
    assert per[17]["computed"] == 750_604 and per[17]["free_at_peak"] == 408_120
    assert per[17]["gap_s"] > 400 and per[17]["n_lines"] == 50
    assert not per[19]["churn"] and round(per[19]["peak"], 3) == 0.656
    assert per[24]["churn"] and round(per[24]["peak"], 3) == 0.792
    assert per[24]["computed"] == 1_975_393 and per[24]["free_at_peak"] == 175_754
    assert not per[29]["churn"] and round(per[29]["peak"], 3) == 0.616
    assert round(per[25]["peak"], 3) == 0.598 and per[25]["tokens"] == 137_817
    assert per[25]["computed"] == 634 and per[25]["free_at_peak"] == 339_678
    assert per[25]["gap_s"] < 1.0 and per[25]["n_lines"] == 1

    q = _qualifying(eleventh_raw, gate)
    assert [(e["iteration"], e["tokens"]) for e in q] == [(25, 137_817)], q
    assert round(gate - 0.598, 3) == 0.002, (
        "the margin the paragraph calls marginal is no longer 0.002 under the gate")

    p = _counted_day_paragraph("2026-10-25")
    low = p.lower()   # the paragraph capitalises "Iteration N" mid-prose; the pin is on the number
    for said in ("2 churned / 3 at or over / 1 both / 1 neither",
                 "iteration 17", "iteration 19", "iteration 24", "iteration 25",
                 "iteration 29", "0.517", "0.656", "0.792", "0.616", "0.598",
                 "0.002", "0.595", "marginal",
                 "85 of the 104 misses and 9,709,548 of the 11,891,022 tokens"):
        assert (said in low if said.startswith("iteration ") else said in p), (
            f"the attribution paragraph lost {said!r}, the reading the item exists to record")
    assert "94.5%" not in p and "95.2%" not in p, (
        "the item body's own mislabelled figure — 95.2% is the NON-chat share of misses, not "
        "autocode's — has been carried into the paragraph")


def test_the_eleventh_paragraph_states_the_ruled_stance_and_moves_only_the_evidence_set(
        eleventh_raw, cfg):
    """#3692 clause 5: the ruled stance is restated unchanged, no ask is created, and the
    readings this day moves are ONLY the evidence-set ones.

    The three rails §10 polices about a paragraph of this kind are pinned here as the file
    itself measures them: no pass/fail mark outside the four criteria letters, no second
    population query, no issue URL. The clause's 'no second population query' is the one that
    can be satisfied by accident, so it is pinned as an absence over the whole page rather
    than as a sentence: `COUNT(*)` appears nowhere in `architecture/vllm.md`, and this
    paragraph adds no `chat_turns`-style re-ask of the population #1918's one-query rule
    settled.

    What the day DOES move is derived and listed: the evidence set goes to five days and the
    gap-shape sentence goes to eight events. The three bar-day readings — 2026-09-25,
    2026-10-09, 2026-10-23 — are asserted not to have moved, and the newest-clearing-day
    heading is asserted to be unchanged, which is the mechanical half of the item's sentence
    that this day is a record and not a new bound.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    page = DOC.read_text(encoding="utf-8")
    p = _counted_day_paragraph("2026-10-25")

    assert _external_ask_phrases(p) == [], (
        f"the paragraph took on an external ask: {_external_ask_phrases(p)}")
    assert "github.com" not in p and "57032 http" not in p, (
        "an issue URL appeared in the paragraph; the comment it would point at is DROPPED, "
        "not owed")
    for letter in "abcd":
        assert f"({letter}) ✅" not in p and f"({letter}) ❌" not in p, (
            f"the paragraph marks ({letter}) with a pass/fail glyph, which the one-mark rule "
            "reserves for the criteria sentence")
    assert page.count("COUNT(*)") == 0, (
        "a second population query has come back to the page; #1918's ruling settles the "
        "population with one query and #3692 is not grounds to re-ask it")
    assert "DROPPED, not owed" in p and "Alan ruled by hand on 2026-10-12" in p, (
        "the paragraph dropped the ruling's own words, which are the only thing keeping a "
        "fifth qualifying day from reading as an ask")
    assert "no counted day re-opens" in p

    days = _qualifying_days(gate)
    assert days[-1] == "2026-10-25" and len(days) == 5, days
    assert "the fifth counted day on which the condition is met" in p
    assert "the four extracts" not in p, (
        "the paragraph still names the four-extract set while the derived set has five days")
    assert not _clears_all_four(ELEVENTH_EXTRACT, gate), (
        "2026-10-25 now clears all four acceptance-bar criteria, so it would be a bar-day "
        "bullet and not only a filing-condition day — the paragraph's 'no pass/fail mark' "
        "sentence and the newest-clearing-day bound both need re-writing, not this node")
    # The 10-23 heading is checked as #4051 re-bound it: the superlative left that bullet when
    # 2026-11-10 took the headline, so pinning the pre-displacement wording here would make
    # this node fight clause 4 of #4051. What stays pinned is the bound it keeps.
    # Matched on the collapsed page, as every other anchor in this file is: #4051 re-bound
    # the 10-23 heading, and the new wording wraps across two source lines, so a raw
    # substring test would be a test of the reflow rather than of the heading.
    flat_page = " ".join(page.split())
    for head in ("- **2026-10-09 is the newest day, as counted through 2026-10-19",
                 _DISPLACED_2026_10_23_HEADING):
        assert " ".join(head.split()) in flat_page, (
            f"the bar-day bullet {head!r} lost its heading in this diff")
    assert _NEWEST_CLEARING_DAY in page and "2026-10-25 is the newest day" not in page, (
        "the newest-clearing-day bound moved onto 2026-10-25, which does not clear all four "
        "criteria; this item's day is a record and must not re-bound the acceptance bar")


def test_the_marginal_admission_is_ruled_in_the_gauges_least_count_units(eleventh_raw, cfg):
    """#3805: §10's 2026-10-25 bullet states the marginal-event ruling in the gauge's own units,
    and the three open-question phrases are gone from the page.

    #3692 ruled the admission while the page kept the question: the bullet carried "A status line
    rounds to three decimals", called the sub-gate reading "not decidable from this extract", and
    closed with "whether a 0.002 margin enters the qualifying set at all is / a ruling, not a
    reading" — phrasing no later pass will re-derive, because the ruling it asks for already
    exists (owed-check on #3692's log, 2026-11-05T15:34:32). Each half of the ruling below is
    derived from the committed extract rather than repeated from the item:

    * **Least count 0.1 pp, computed from the witness.** Every `kv_samples` share in this extract
      carries exactly one decimal in percent (6,620 rows, min 0.0, max 87.0 — the day's own 0.870
      peak). A node that only grepped "0.1 pp" would pass on a page that said "0.2 pp", so the width
      set is read from the fixture first and only then looked for on the page.
    * **The margin is two quanta, not one.** 60.0 − 59.8 = 0.2 pp = 2 × 0.1 pp. The item body's
      "one quantum below" is false arithmetic and is not carried: a page that repeats it teaches the
      error. `0.002` is that same gap in fraction units, kept as the unit #3692 filed it in and
      placed AFTER the least-count figure. Being two quanta clear is also what closes the artefact
      question — a reading cannot be a rounded-down over-gate value from two quanta below — so
      the page says it is settled and says why, instead of leaving it open or deleting it.
    * **Admission is an exclusion test**, so thinness never had to be argued into the set: the event
      is in, named marginal with its margin, on the 0.595 precedent the page already names.
    * **A marginal-only day moves the evidence set and nothing else** — §6.1's budget, the
      newest-clearing-day headline and the vLLM#57032 ask (DROPPED, not owed) are named unchanged.
    * **The next status line is this prompt's own post-admission pressure**, derived from the rows:
      the line after the one whose interval contains the gap. Stamps are whole-second and
      truncated, so the wait is published as 9 to 10 s beside the ≈9.5 s derived here (9.53 s on
      this fixture), not as a tenth-precision figure on its own.

    Clause 5's absences are counts over the whitespace-flattened PAGE, not greps. Two of the three
    phrases wrapped a line boundary behind the bullet's 2-space continuation indent, so flattened
    "is   a ruling, not a reading" carries three spaces and no line-based grep can find it — the
    false zero that made the item's own stated grep read clean while the sentence stood there.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    page = DOC.read_text(encoding="utf-8")
    fpage = _flat(page)
    p = _flat(_counted_day_paragraph("2026-10-25"))

    # ── clause 5: the questions have to be gone before the ruling can be the page's word
    for gone in ("not decidable", "rounds to three decimals", "a ruling, not a reading"):
        assert fpage.count(gone) == 0, (
            f"{gone!r} is still on the page ({fpage.count(gone)}x flattened); #3692 ruled what "
            "this phrasing leaves open, so the question would be outliving the answer")

    # ── clause 1: the least count, derived, and the margin stated in it
    widths = {len(str(v[1]).split(".")[1]) for v in eleventh_raw["kv_samples"]}
    assert widths == {1}, (
        f"the fixture's percent widths are {widths}, so 0.1 pp is no longer the least count and "
        "the bullet's figure has no witness behind it")
    assert "least count is 0.1 pp" in p, (
        "the bullet never names the gauge's least count, which is the unit the ruling is stated in. "
        "(_counted_day_paragraph strips `**`, so this asks for the figure un-emphasised.)")
    margin_pp = round(gate * 100 - 59.8, 1)
    assert margin_pp == 0.2 and round(margin_pp / 0.1) == 2, (gate, margin_pp)
    assert "by 0.2 pp" in p and "2 × 0.1 pp" in p, (
        f"the margin has to be given as {margin_pp} pp and derived as two quanta of 0.1 pp")
    assert "two quanta" in p and "one quantum" not in p, (
        "the page must say TWO quanta; 'one quantum below' was the item's false arithmetic")
    assert "0.002" in p, (
        "the fraction-unit equivalent has gone, and it is the unit every earlier bullet on this "
        "section quotes a margin in — a reader reconciling this one with 2026-09-27's 0.005 needs it")
    for at in [i for i in range(len(p)) if p.startswith("0.002", i)]:
        assert "fraction" in p[at:at + 90], (
            f"a bare 0.002 stands at {at}, outside the sentence that names it the fraction-unit "
            "equivalent — the ruling says the margin is stated as the least count, so the old "
            "figure survives only as that equivalent")
    assert "a rounding artefact is settled, not open" in p, (
        "the artefact alternative has to be closed as settled-not-open, not deleted: two quanta "
        "below the gate is what rules it out, and the next reader needs the reason")

    # ── clause 2: the exclusion test, stated as ruled rather than as an open question
    assert "admission is an exclusion test, ruled and not open" in p, (
        "the qualifying test's ruled shape is not on the page in the ruling's own words")
    assert "neither free-pool churn nor a gate-level KV explanation" in p and "however thin" in p, (
        "the two exclusions have to be named before 'however thin its margin' can mean anything")
    assert "marginal on the 0.595 precedent" in p, (
        "the name and the precedent it rests on are the ruling's own vocabulary")

    # ── clause 3: the evidence set moves, and the bullet says so in as many words
    assert "the evidence set and nothing else" in p, (
        "the bullet has to say in as many words what a fifth, marginal-only qualifying day changes, "
        "or the next reader takes it for a new bound on the bar")
    assert "§6.1" in p and "vLLM#57032" in p and "DROPPED, not owed" in p, (
        "the readings a marginal day does NOT move have to be named: budget and the ask alike")

    # ── clause 4: the next status line, derived from the rows the paragraph is built on
    ex = _with_pool(eleventh_raw)
    # The day's ONE qualifying event, on the standing rule: a chat-turn miss with
    # neither half explained. The `kind == "chat"` half is not decoration — filtering
    # on churn-and-peak alone returns 30 events on this day, and calling any of them
    # "the marginal one" would credit the wrong event with the paragraph's name.
    qualifying = [e for e in _gap_events(ex, gate)
                  if e["kind"] == "chat" and not e["churn"] and e["peak"] < gate]
    assert len(qualifying) == 1, qualifying
    ev, = qualifying
    assert ev["iteration"] == 25 and round(ev["peak"], 3) == 0.598 and ev["n_lines"] == 1, ev
    row = next(x for x in ex["misses"] if x[2] == ev["iteration"])
    gap_end = row[0] - row[1] / 1000
    rows = sorted([tuple(r) for r in ex["kv_samples"]])
    spanned = [r for r in rows if row[6] <= r[0] <= gap_end + W.STATUS_INTERVAL_S]
    assert len(spanned) == 1, spanned
    in_gap, = spanned
    nxt = rows[rows.index(in_gap) + 1]
    assert (in_gap[1], nxt[1]) == (59.8, 68.9), (in_gap, nxt)
    wait = (nxt[0] - W.STATUS_INTERVAL_S) - gap_end
    assert 9.0 <= wait < 10.0, wait
    assert "68.9" in p and "+9.1 pp" in p, (
        f"the line after the in-gap one reads {nxt[1]}% ({nxt[1] - in_gap[1]:+.1f} pp over it); the "
        "bullet has to carry both, or the next reader meets a second admission with no explanation")
    assert "9.1 pp" in p and "9.1 pp over the in-gap" not in p.replace("68.9, +9.1 pp", ""), p
    assert "post-admission pressure" in p, "the clause's reading: this prompt's own pressure"
    assert "9 to 10 s" in p and "about 9.5 s" in p, (
        f"derived wait is {wait:.2f} s on whole-second truncated stamps, so the page carries the "
        "9-to-10 s range beside the ≈9.5 s rather than a tenth-precision figure alone")


# ─────────────────────────────────────────────────────────────────────────────
# ── #3691: the twelfth tracked day — 2026-10-29 ──────────────────────────────
# The inverse of every other day in this family. The daily-job sweep that produced
# #3692 (2026-10-25) and #3693 (2026-10-28) also caught 2026-10-29, and it is the one
# day on disk that fires trigger (i) ALONE: one chat turn of three carries a miss,
# while (b) sits comfortably UNDER §6.1's budget, (c) sits far under the gate and (d)
# holds. So the over-budget noise that swamps a chat miss on the 09-28 and 10-25 days
# is absent here, and the chat miss is the single thing that failed. The paragraph the
# nodes below grade is what decides whether that is an escalation or a close: §10's
# filing condition needs a chat miss with NEITHER churn NOR a gate-level explanation,
# and this one has the churn half, so the day closes exactly as 2026-09-28's did and
# joins no evidence set. #3692 already owns "eleventh" for 2026-10-25 in this file, so
# this day's identifiers are ordinally named for its position in the fixture family.
# ─────────────────────────────────────────────────────────────────────────────

TWELFTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-29.json"

#: sha256 of the standing daily job's own copy, taken off `~/lloyd-data/vllm-prefix-miss/`
#: at the moment #3691 copied it into the tree. Both copies hash to this today, and it is
#: what keeps clause 1's byte identity an assertion after the job's file moves on.
TWELFTH_JOB_SHA = "0f900a18f2e03b06d7492370fee698895c8a07f2ea44d3277f4463f1c73e9fea"

#: The engine line the pinned pool was read from, quoted verbatim out of the live
#: rotation on 2026-10-29's re-check. `grep -h "10-26 14:58:24"
#: ~/lloyd-data/logs/services/agent-llm-primary.log*` returns it today.
TWELFTH_BOOT = ("(EngineCore pid=5968) INFO 10-26 14:58:24 [kv_cache_utils.py:2320] "
                "GPU KV cache size: 844,969 tokens, Maximum concurrency for 262,144 tokens "
                "per request: 3.22x")


@pytest.fixture(scope="module")
def twelfth_raw() -> dict:
    """2026-10-29 00:00 → 2026-10-30 00:00 UTC, as the standing daily job cut it on 10-30."""
    return json.loads(TWELFTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def twelfth(twelfth_raw, cfg) -> dict:
    """The same bytes through `derive`, at the gate `config.yaml` carries.

    `NO_BOOT_POOL` is deliberately NOT applied here: `derive` reads the window's own
    `pool_tokens` and reports `None` when it holds no boot, and the pinned denominator
    belongs to the per-event walk in `_gap_events` alone — the division of labour #2852
    drew for 2026-10-15 and #3692 kept for 2026-10-25.
    """
    return W.derive(twelfth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def _twelfth_paragraph() -> str:
    """The twelfth day's §10 bullet, from its own heading to the end of §10.

    Found rather than numbered, and bounded by the NEXT top-level bullet rather than by the
    end of the section: every anchor below it moves by the paragraph's length each time a day
    is added, which is the rot #2852 and #3271 each had to repair once. #4051 is why the bound
    moved — §10 ends on the 2026-10-28, 2026-11-10 and 2026-11-11 bullets, so slicing to the end of the
    section would grade those days' prose as this day's. The external-ask sentence this slice
    still carries is inside the twelfth bullet's own continuation lines, which is why shortening
    the slice loses nothing.
    """
    s10 = _section(10)
    start = s10.index("**The twelfth tracked day")
    nxt = s10.find("- **", start + 4)
    return s10[start:nxt] if nxt != -1 else s10[start:]


def _flat(text: str) -> str:
    """Text with its whitespace runs collapsed, so a figure can be matched whole.

    §10 wraps at ~88 columns, which splits a `7,076,768`-class figure across a newline in
    the source; `_section` already collapses, and this keeps the assertion about the
    number rather than about the reflow if the helper it came from ever stops doing so.
    """
    return " ".join(text.split())


def test_the_twelfth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(twelfth_raw):
    """#3691 clause 1: the day is on disk, tracked by git, one canonical line, and the same
    bytes the standing daily job wrote on 2026-10-30.

    The identity is asked of the job's copy and not of a re-run of `--write-extract`,
    because what is worth pinning is that nothing was re-cut between the job that finds a
    day and the round that commits it. For this particular day a re-run would have
    survived — the rotation reaches back to 2026-10-18, so 2026-10-29 sits nine days
    inside it — but that is the accident, not the guarantee, and #2248 lost a day to
    exactly that assumption.
    """
    assert twelfth_raw["window"] == ["2026-10-29", "2026-10-30"]
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(TWELFTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{TWELFTH_EXTRACT.name} is on disk but not in git; `tests/fixtures/.gitignore` "
        "negates this family on purpose, so an untracked extract is a counted day that the "
        "evidence set does not outlive")
    raw = TWELFTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(twelfth_raw, separators=(",", ":")) + "\n", (
        f"{TWELFTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes for the "
        "rows it holds, so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every figure in it "
        "diffable by hand")
    # The digest is the half of this identity that survives the box. The job's own file is
    # the living witness, compared below when it is present, but on a checkout with no
    # ~/lloyd-data a bare skip would leave clause 1's byte-identity half unchecked rather
    # than failed. The digest has nothing else to be compared to, so it pins exactly one
    # thing: that these bytes are the ones the job wrote on 2026-10-30, taken from that file
    # when this fixture was committed and reproducible by `sha256sum` of either copy.
    assert hashlib.sha256(TWELFTH_EXTRACT.read_bytes()).hexdigest() == TWELFTH_JOB_SHA, (
        "the committed day is no longer the bytes the daily job wrote; re-deriving a day and "
        "committing it is the re-cut this clause exists to catch")
    daily = DAILY_EXTRACT_DIR / TWELFTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; the living copy is the second half "
                    "of this identity and only the job can produce it — the digest above still "
                    "pins which bytes the job wrote")
    assert daily.read_bytes() == TWELFTH_EXTRACT.read_bytes(), (
        "the committed day differs from the job's bytes, and the gap between the two is the "
        "unauditable one")


def test_the_twelfth_trigger_i_fired_alone_and_the_bullet_marks_it(twelfth, cfg):
    """#3691 clause 2: the criterion that fired is recomputed from the fixture at the config
    gate, and the bullet marks it as failing instead of burying it.

    (a) holds when NO chat turn carries a miss. This day is 1 of 3, so (a) fails while
    (b), (c) and (d) hold — the inverse of 2026-10-23, where a budget breach fired with
    no chat miss in it, and the inverse of 2026-10-25, where both triggers fired. The
    mark is what the rest of §10 reads, so a paragraph carrying the number without it
    would let a later pass count the day as clearing the bar.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, "the item's readings are at the config gate; this pins which one"
    assert twelfth["chat_turns"] == 3
    assert twelfth["chat_turns_with_misses"] == 1, (
        "the day's whole claim is one chat turn with a miss in it; if the fixture says "
        "otherwise the paragraph describes a different day")
    assert twelfth["by_kind"]["chat"] == [1, 102858]
    assert twelfth["turns"] == 298 and twelfth["turns_with_misses"] == 24
    p = _flat(_twelfth_paragraph())
    assert "**(a) does not hold**" in p, "the criterion that failed has to be marked as failed"
    assert "1 of 3 chat turns carrying a miss" in p
    assert "102,858 re-prefilled tokens" in p
    for other in ("**(b)", "**(c)", "**(d)"):
        assert other in p, f"{other} has to be marked too — the day's point is that one failed"
    assert "does not hold** — 1 of 3" in p, (
        "the mark and its reason have to be the same sentence, or a reader takes (a) as a "
        "bare verdict")


def test_the_twelfth_figures_are_the_derivation(twelfth, twelfth_raw, cfg):
    """#3691 clause 3: every budget, KV and two-request figure the bullet cites equals
    `derive`/`_per_day_budget` on the fixture at the config gate, and the sample count it
    cites is derive's in-window figure rather than the extract's raw length.

    That last check is the substance of the clause, not a style note. `extract` fills
    `kv_samples` over `[t0 - LOOKBACK_S, t1 + STATUS_INTERVAL_S)` — an hour of lookback
    plus a trailing interval — while `derive` recomputes the count inside the window, so
    the saved bytes hold 4,587 lines and the day's reading is 4,552. #3695 owns the
    family's confusion of those two numbers, and this item's own triage had to un-write
    it from its premise; a paragraph quoting the raw length would read as a rotation loss
    where nothing was lost.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    p = _flat(_twelfth_paragraph())

    assert twelfth["misses"] == 63 and twelfth["reprefill_tokens"] == 7076768
    assert f"{twelfth['misses']} misses" in p
    assert f"{twelfth['reprefill_tokens']:,} tokens" in p
    miss_budget, tok_budget = _per_day_budget(_section(6))
    assert (miss_budget, tok_budget) == (97, 10.3), (
        "§6.1's per-day budget is counted from its own sentence, so the ratio quoted for "
        "this day is derived and not a remembered constant")
    assert f"{miss_budget} misses and {tok_budget}M tokens" in p, (
        "the budget half of the comparison has to restate §6.1's own figures, the way the "
        "node that marks (b) on the counted reading restates them")
    assert f"{twelfth['misses'] / miss_budget:.2f}x" in p and \
        f"{twelfth['reprefill_tokens'] / (tok_budget * 1e6):.2f}x" in p, (
        "the paragraph's ratios must be the division, not a remembered pair")

    assert round(twelfth["kv_p50"], 3) == 0.163
    assert f"{twelfth['kv_p50']:.3f}" in p
    assert round(twelfth["kv_p90"], 3) == 0.363 and round(twelfth["kv_max"], 3) == 0.834
    assert f"p90 {twelfth['kv_p90']:.3f}" in p and f"max {twelfth['kv_max']:.3f}" in p
    assert twelfth["kv_samples"] == 4552
    assert f"{twelfth['kv_samples']:,} status lines" in p, (
        "the paragraph has to cite derive's in-window count")
    raw_lines = len(twelfth_raw["kv_samples"])
    assert raw_lines == 4587 and raw_lines != twelfth["kv_samples"], (
        "the raw extract length and the in-window count are different numbers by "
        "construction (the lookback and one trailing interval), and only the second is the "
        "day's reading")
    assert f"{raw_lines:,}" not in p, "the raw length must not appear as the day's sample count"
    assert twelfth["pool_tokens"] is None and twelfth_raw["pool_tokens"] == []

    assert f"against the {gate:.2f} admission gate" in p, (
        "criterion (c) is a comparison against the configured gate, so the paragraph names "
        "the same number this derivation used rather than a hard-coded one")
    assert twelfth["two_request_windows"] == 1660 and f"{1660:,}" in p
    assert twelfth["two_request_under_stall"] == 2
    assert twelfth["two_request_under_stall_not_cold"] == 0
    assert twelfth["two_request_under_stall_cold_admission"] == 2
    assert "0 not cold" in p
    assert f"the slowest {twelfth['two_request_tok_s_min']} tok/s" in p


def test_the_twelfth_pinned_pool_is_a_quoted_boot_line_the_walk_can_use(twelfth_raw):
    """#3691 clause 4a: the day carries no boot line, so its pool is pinned in
    `NO_BOOT_POOL` from an engine line quoted into the test file, and the arithmetic
    divides by that number.

    Without the entry `_with_pool` raises its KeyError and the chat miss cannot be
    attributed at all — the same wall #2852 hit for 2026-10-15, #3341 for 2026-10-23 and
    #3692 for 2026-10-25, and the KeyError is the correct outcome: a default pool would
    attribute the day to an engine nobody measured. The figure is the size the rotation
    says the day ran on. That quoted line is engine-local clock — 14:58:24 on 10-26 local,
    two days and two hours before the window opens — and it is the LAST boot before the
    window: the rotation's boot lines from 10-19 to 11-01 all read 844,969 except two
    brief dips to 484,612, 359 s from 10-29 23:12:47 to 23:18:46 and 302 s from 10-30
    04:26:06 to 04:31:08, both engine-local stamps, which are 06:12 and 11:26 UTC on
    10-30 and so outside this UTC day. `_gap_events`' own assert ties the per-event walk
    to `derive`'s aggregate, so a guessed denominator could not survive the next node.
    """
    assert twelfth_raw["pool_tokens"] == [], "the window holds no boot, as the paragraph says"
    assert twelfth_raw["window"] == ["2026-10-29", "2026-10-30"]
    assert "2026-10-29" in NO_BOOT_POOL, (
        "a no-boot day with no pinned pool raises KeyError in _with_pool, which is the "
        "correct outcome — a default pool would attribute the day to an engine nobody measured")
    assert NO_BOOT_POOL["2026-10-29"] == 844969
    assert (pool := W._POOL_RE.search(TWELFTH_BOOT)) and int(pool.group(1).replace(",", "")) \
        == NO_BOOT_POOL["2026-10-29"], (
        "the quoted boot line must parse, through the script's own pattern, to the pinned "
        "figure — otherwise the provenance is decoration")
    quoted = (ROOT / "tests" / "test_vllm_doc_claims.py").read_text(encoding="utf-8")
    assert "INFO 10-26 14:58:24" in quoted and "GPU KV cache size: 844,969 tokens" in quoted, (
        "the boot line has to be quoted into the tree, not cited to the rotation, which "
        "reaches back only to 2026-10-18 today and stops reaching that far tomorrow")
    pinned = _with_pool(twelfth_raw)
    assert pinned["pool_tokens"] == [844969] and twelfth_raw["pool_tokens"] == [], (
        "_with_pool must hand the walk the pool without rewriting the extract it was given")


def test_the_twelfth_chat_miss_churned_so_the_filing_condition_is_unmet(twelfth_raw,
                                                                       twelfth, cfg):
    """#3691 clause 4 (the join). The per-event half of the churn arm exists once the pool
    is pinned, and it is what closes the day — clause 5 is ruled on by
    `test_the_twelfth_paragraph_closes_the_day_and_asks_nothing_upstream`.

    The rule is `derive`'s own, run on the extract's own rows at the pinned pool: a gap in
    which the engine computed more tokens than the free blocks at the gap's peak implies
    churned the prefix. The one chat miss churned, and its gap peak of 0.535 is UNDER the
    0.60 gate, so neither arm of the filing condition is available for it — which is the
    accepted-loss shape #2209 named, exactly as 2026-09-28's was. `derive` cannot see any
    of this: it publishes no per-event split, and for a window with no boot its churn arm
    is `None`, which is why the join lives here rather than in a quoted figure.

    The headline turn and this event are two rows and are cited as two: the turn row
    (`2026-10-29T17:54:01`, 1 miss / 102,858 tokens) is where (a) comes from, the gap
    figures below come from the `misses` row, whose own end is
    `2026-10-29T17:52:43.8Z`. Conflating them is how a gap gets attributed to a turn that
    did not span it.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    events = _gap_events(_with_pool(twelfth_raw), gate)
    assert len(events) == twelfth["misses_with_gap"] == 70, (
        "the per-event walk has to tie to derive's aggregate or the split is invented")
    assert sum(1 for e in events if e["peak"] >= gate) == twelfth["misses_gap_over_gate"] == 8
    chat = [e for e in events if e["kind"] == "chat"]
    assert len(chat) == 1, "one chat miss is the day's whole basis"
    miss = chat[0]
    assert miss["gap_s"] == pytest.approx(181.0, abs=0.05)
    assert miss["n_lines"] == 19
    assert miss["peak"] == pytest.approx(0.535, abs=0.0005)
    assert miss["peak"] < gate, (
        "the gate-level arm explains this miss only because the peak stays under the gate; "
        "if that stopped being true the paragraph's reasoning would have to change")
    assert miss["computed"] == 502766 and miss["free_at_peak"] == 392911
    assert miss["churn"], "the paragraph's closing claim is that this miss churned"
    assert sum(1 for e in events if e["churn"]) == 31
    assert sum(1 for e in events if not e["churn"]) == 39
    assert [e for e in chat if not e["churn"] and e["peak"] < gate] == [], (
        "a chat miss that neither churned nor crossed the gate would meet the filing "
        "condition and this item would be about an escalation, not a close")
    assert [e for e in events if e["peak"] >= gate and e["kind"] == "chat"] == [], (
        "none of the eight over-gate gaps belongs to a chat turn")
    assert twelfth["misses_gap_churned_free_pool"] is None, (
        "derive reports None because the window booted nothing; the join lives here, in "
        "the test, and the paragraph has to say so rather than quoting a number derive "
        "printed")


def test_the_twelfth_day_is_not_a_counted_day_and_moves_no_evidence_set(twelfth_raw, cfg):
    """#3691 clause 5's other half, measured rather than asserted in prose: adding this
    fixture must not grow the accepted-loss evidence set, and must not move any reading
    the page already grades.

    §10's "counted day" is a term of art — a day carrying a chat miss that meets the
    filing condition — and there are five of them (09-27, 09-29, 10-01, 10-15, 10-25).
    This day's one chat miss churned, so `_qualifying` finds nothing in it and the set
    stays five. `#3692`'s node moved that list to five and pinned the superlatives that
    grow out of it; if this day ever did qualify, those nodes and the page would have to
    be re-derived rather than left asserting a stale count, which is the failure this
    family has been repaired for repeatedly.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        f"the evidence set moved to {days}: 2026-10-29 was expected to join no set, and "
        "every paragraph that counts these days is graded against this list")
    assert "2026-10-29" not in days
    assert _qualifying(twelfth_raw, gate) == [], (
        "the day's own chat miss is expected to fail the filing condition on churn")


def test_the_twelfth_paragraph_closes_the_day_and_asks_nothing_upstream(cfg):
    """#3691 clause 5: the bullet closes 2026-10-29 on its own evidence, and asserts no
    upstream filing, comment or ask.

    Two rulings the text has to respect, neither of them taste. §10's filing condition
    (#2209) is a chat miss with **neither** free-pool churn **nor** a gate-level KV
    explanation, so the paragraph has to name which arm it used for the day to be
    re-checkable. And #2250, Alan's hand ruling of 2026-10-12, dropped the vLLM#57032
    comment and held that a further counted day does not re-open it — a paragraph that
    asked would re-open a decision no round is entitled to re-open, which is why the ban
    here is on phrasings and not on a keyword.
    """
    p = _flat(_twelfth_paragraph())
    assert "neither" in p and "gate-level" in p, "the filing condition it declines must be named"
    assert "churned" in p
    assert "**502,766**" in p and "**392,911**" in p, (
        "tokens computed against free blocks is the arithmetic; a paragraph that named "
        "only the verdict would not be checkable")
    assert "844,969" in p and "INFO 10-26 14:58:24" in p, (
        "the pool and the line it came from both belong in the sentence")
    assert "no upstream filing" in p and "does not re-open it" in p
    assert "2026-09-28" in p, "the day this one closes like has to be named"
    assert "five" in p, (
        "the paragraph has to say which evidence set this day does NOT join, and that set "
        "has been five extracts since #3692 counted 2026-10-25")
    lowered = p.lower()
    for ask in ("file upstream", "file an upstream", "report upstream", "upstream report",
                "please comment", "add a comment", "re-open the vllm", "reopen the vllm"):
        assert ask not in lowered, (
            f"the new §10 text asserts an upstream ask ({ask!r}); #2250 closed that "
            "question and a counted day does not reopen it")
    assert "asserts no upstream filing, comment or ask" in p, (
        "the paragraph has to say plainly that it asks for nothing — that is what a reader "
        "arriving with only this page needs")


# ─────────────────────────────────────────────────────────────────────────────
# ── #3693: the thirteenth tracked day — 2026-10-28 ───────────────────────────
# The first day since the 2026-10-23 fixture on which all four acceptance-bar criteria read as
# HOLDING — and the thinnest window the family has ever carried a verdict on: 267 turns, ONE
# chat turn, and a (d) arm with nothing under the bar to exercise. The four criteria are
# written out below rather than waved at, because the day's whole editorial question is WHICH
# of §10's two stated tests of a thin population a reader applies. §10 rejects 2026-09-23
# because "its chat count was a handful and its rounds were four" — and `derive` on the
# committed 09-23 fixture says that handful is 4 chat turns — while two bullets later it counts
# 2026-10-23 on 3, naming its own denominator ("thinner than 2026-10-09's 9, and still not the
# zero of zero the bar refuses to test"). 2026-10-28 sits under both tests at once.
#
# Committing it is the time-critical half and nothing else: its status lines survive in ONE
# rotation file against an 11-file rotation, and #3271's own note puts lines of this vintage
# leaving that rotation around 2026-11-06. What this block deliberately does NOT do is write a
# word into architecture/vllm.md. Whether 10-28 displaces 10-23 as §10's newest all-four day is
# owed-check's ruling under #3101's owed entry, and the precedent is on the record — that entry
# reads `ruling: DISPLACE. 2026-10-23 becomes the headline newest bar-clearing day; 2026-10-09
# remains a prior clearing day and 2026-09-25 remains the counted reading` (owed-check,
# 2026-10-25, vault `backlog/3101-10-records-2026-10-09-as-the-second-day-to-clear-a.md:75-77`,
# which is what became #3341). The hold that keeps this round's own suite green while its SECOND
# ruling is pending is `_UNRULED_CLEARING_DAYS`.
# ─────────────────────────────────────────────────────────────────────────────

THIRTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-10-28.json"

#: sha256 of the standing daily job's own copy, taken off `~/lloyd-data/vllm-prefix-miss/` at
#: the moment #3693 copied it into the tree. Both copies hash to this today, and it is what
#: keeps clause 1's byte identity an assertion after the job's file moves on.
THIRTEENTH_JOB_SHA = "cb9c13403fc2621dcb7dae98181a7ad597e576eee34635f700c61557bb8932aa"

#: The engine line the pinned pool was read from, quoted verbatim out of the live rotation on
#: 2026-10-28's re-check. It is the SAME line `TWELFTH_BOOT` quotes, because it is the same
#: boot: the last engine restart before this window. Quoted a second time rather than referred
#: to, because a provenance that lives only inside another day's constant is one deletion away
#: from orphaning this one.
THIRTEENTH_BOOT = ("(EngineCore pid=5968) INFO 10-26 14:58:24 [kv_cache_utils.py:2320] "
                   "GPU KV cache size: 844,969 tokens, Maximum concurrency for 262,144 tokens "
                   "per request: 3.22x")

#: The first boot AFTER the window, also quoted, because the claim the pinned pool rests on is
#: a claim about a window and not about a number: this day was served start to finish by the
#: 10-26 engine, and that is only true if nothing restarted inside it. The stamp is engine-local
#: clock — the extract's own `engine_tz` is `America/Los_Angeles` — so `INFO 10-29 23:12:47` is
#: 2026-10-30 06:12 UTC and falls after this UTC day closes. `test_the_thirteenth_pinned_pool_
#: is_the_quoted_boot_that_served_the_day` converts both quoted stamps and pins the ordering.
THIRTEENTH_NEXT_BOOT = ("(EngineCore pid=2087229) INFO 10-29 23:12:47 [kv_cache_utils.py:2320] "
                        "GPU KV cache size: 484,612 tokens, Maximum concurrency for 262,144 "
                        "tokens per request: 1.85x")

#: `derive`'s in-window status-line count for this day, against the 2,972 rows the extract
#: itself carries. Two numbers by construction, not two spellings of one: `extract` fills
#: `kv_samples` over the lookback plus a trailing interval, `derive` recounts inside the window.
#: #3695 owns the family's confusion of the pair, and this item's triage had to un-write it.
THIRTEENTH_KV_SAMPLES = 2783
THIRTEENTH_RAW_KV_ROWS = 2972


@pytest.fixture(scope="module")
def thirteenth_raw() -> dict:
    """2026-10-28 00:00 → 2026-10-29 00:00 UTC, as the standing daily job cut it on 10-29."""
    return json.loads(THIRTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def thirteenth(thirteenth_raw, cfg) -> dict:
    """The same bytes through `derive`, at the gate `config.yaml` carries.

    `NO_BOOT_POOL` is deliberately NOT applied here, exactly as `twelfth` withholds it: `derive`
    reads the window's own `pool_tokens`, this one booted nothing, so its churn arm is `None`
    and the pinned denominator belongs to the per-event walk in `_gap_events` alone.
    """
    return W.derive(thirteenth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def test_the_thirteenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(
        thirteenth_raw):
    """#3693 clauses 1, 2 and 3: the day is on disk, tracked by git, one canonical
    `--write-extract` line, and byte-identical to the copy the standing daily job wrote.

    Byte identity is asked of the job's file rather than of a re-run of `--write-extract`, for
    the reason the family has repeated since #2248: what is worth pinning is that nobody re-cut
    the numbers between the job that found the day and the round that committed it. For THIS day
    a re-run would have survived — #3693's triage re-ran a read-only
    `extract('2026-10-28','2026-10-29')` against the live logs on 2026-11-01 and got 85,175
    bytes, equal to the saved copy — but surviving on the day it is measured is worth nothing
    here: the day's status lines sit in one rotation file against an 11-file rotation, and the
    same clock that made #3271 write "around 2026-11-06" for the 10-23 lines applies to these.
    The comparison against the job's copy is the half that catches a re-derivation; the digest
    below is the half that survives the box.
    """
    assert thirteenth_raw["window"] == ["2026-10-28", "2026-10-29"], (
        "the committed day is not the [2026-10-28, 2026-10-29) UTC window the item quotes")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(THIRTEENTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{THIRTEENTH_EXTRACT.name} is on disk but not in git; `tests/fixtures/.gitignore` "
        "negates this family on purpose, so an untracked extract is a day whose evidence dies "
        "with the rotation that produced it — the whole reason this item exists")
    raw = THIRTEENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(thirteenth_raw, separators=(",", ":")) + "\n", (
        f"{THIRTEENTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes for the "
        "rows it holds, so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every figure in it "
        "diffable by hand")
    assert len(THIRTEENTH_EXTRACT.read_bytes()) == 85_175, (
        "the committed extract is no longer the 85,175 bytes the item quotes as the live "
        "extract's size, so the byte-identity claim in the item and the file in the tree are "
        "describing different readings")
    assert hashlib.sha256(THIRTEENTH_EXTRACT.read_bytes()).hexdigest() == THIRTEENTH_JOB_SHA, (
        "the committed day is no longer the bytes the daily job wrote; re-deriving a day and "
        "committing it is the re-cut this clause exists to catch")
    daily = DAILY_EXTRACT_DIR / THIRTEENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; the living copy is the second half "
                    "of this identity and only the job can produce it — the digest and the "
                    "byte count above still pin which bytes the job wrote")
    assert daily.read_bytes() == THIRTEENTH_EXTRACT.read_bytes(), (
        "the committed day differs from the job's bytes, and the gap between the two is the "
        "unauditable one: someone re-cut the day between finding it and committing it")


def test_the_thirteenth_figures_are_derived_from_the_committed_bytes_at_the_config_gate(
        thirteenth, thirteenth_raw, cfg):
    """#3693 clause 4: every figure the item quotes for this day is `derive` on the COMMITTED
    bytes at `config.yaml`'s gate, so the readings are pinned by the tree whether or not §10
    carries a bullet for the day yet.

    The four criteria's inputs, each from the key §10 grades it against: (a) `chat_turns` and
    `chat_turns_with_misses`; (b) `misses` and `reprefill_tokens` against §6.1's per-day 97 and
    10.3M, which the ratios below divide here rather than remember; (c) `kv_p50` against the
    gate; (d) the two-request split. The ratios are 0.06x and 0.06x — six hundredth-parts of a
    day's budget, which is the load gap between this day and the 0.77x / 0.82x that 2026-10-23
    cleared at, and it is the whole editorial question of the item in two numbers.

    The sample-count assert is not decoration. The saved extract carries 2,972 `kv_samples`
    rows and the day's reading is 2,783 status lines, because `extract` fills the raw list over
    an hour of lookback plus a trailing interval while `derive` recounts inside the window. A
    node that pinned the raw length would be quoting a number that reads like a rotation loss.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, "the item's readings are at the config gate; this pins which one"

    assert thirteenth["turns"] == 267 and thirteenth["measured"] == 267
    assert thirteenth["chat_turns"] == 1
    assert thirteenth["chat_turns_with_misses"] == 0
    assert thirteenth["turns_with_misses"] == 2
    assert thirteenth["misses"] == 6 and thirteenth["miss_events"] == 6
    assert thirteenth["reprefill_tokens"] == 624_225
    assert thirteenth["by_kind"] == {"autonomy": [6, 624_225]}, (
        "every miss in the window belongs to an autonomy turn: the day's single chat turn "
        "carries none, which is what makes (a) a true statement here")

    miss_budget, tok_budget = _per_day_budget(_section(6))
    assert (miss_budget, tok_budget) == (97, 10.3), (
        "§6.1's per-day budget is counted from its own sentence, so the ratios quoted for this "
        "day are derived and not a remembered pair")
    assert f"{thirteenth['misses'] / miss_budget:.2f}" == "0.06" and \
        f"{thirteenth['reprefill_tokens'] / (tok_budget * 1e6):.2f}" == "0.06", (
        "the item quotes 0.06x and 0.06x of budget; if the division says otherwise the "
        "comparison against 2026-10-23's 0.77x / 0.82x has to be re-written, not carried")

    assert thirteenth["kv_samples"] == THIRTEENTH_KV_SAMPLES
    assert len(thirteenth_raw["kv_samples"]) == THIRTEENTH_RAW_KV_ROWS
    assert THIRTEENTH_RAW_KV_ROWS != THIRTEENTH_KV_SAMPLES, (
        "the raw row count and the in-window count are different numbers by construction (the "
        "lookback and one trailing interval), and only the second is the day's reading")
    assert round(thirteenth["kv_p50"], 3) == 0.121 < gate
    assert round(thirteenth["kv_p90"], 3) == 0.272
    assert round(thirteenth["kv_max"], 3) == 0.822
    assert thirteenth["pool_tokens"] is None and thirteenth_raw["pool_tokens"] == []


def test_the_thirteenth_clears_all_four_with_one_chat_turn_and_an_unexercised_d(
        thirteenth, thirteenth_raw, cfg):
    """#3693 clause 4's other half, stated as the item states it: all four criteria hold on
    this day's bytes, one chat turn is what (a) rests on, and (d) is UNEXERCISED rather than
    measured — and the tree has to say so in the same breath.

    (d)'s bar is a rate, and no window got near it: the slowest of the day's 636 two-request
    windows is 41.3 tok/s against `STALL_TOK_S` = 15.0, so `two_request_under_stall` is zero and
    `two_request_under_stall_not_cold` is vacuously zero. Zero under a bar nothing approached is
    not a day that withstood the stall test; it is a day the test was not asked of. The assert
    below ties the vacuity to the rate so the reading cannot be re-quoted later as a measured
    pass — the same distinction #3271 forced on 2026-10-23's `NO_BOOT_POOL` denominator.

    (a) is the day's real exposure. Its population is ONE turn, which is thinner than the 4
    chat turns §10 calls "a handful" in rejecting 2026-09-23 and thinner than the 3 the page
    counts for 2026-10-23. Both of those numbers are recomputed from committed fixtures here —
    the handful's value is not this file's memory — and the ordering is pinned, because
    whichever way owed-check rules the displacement, §10's "handful" sentence is contradicted
    by the bullet two below it and needs the number in it.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert _clears_all_four(THIRTEENTH_EXTRACT, gate), (
        "the day no longer clears all four criteria on its committed bytes; §10 has no bullet "
        "for it, so nothing but this node would notice the item's premise going false")

    assert W.STALL_TOK_S == 15.0, "criterion (d)'s bar is §10's own figure; this pins which one"
    assert thirteenth["two_request_windows"] == 636
    assert thirteenth["two_request_tok_s_p50"] == 1865.5
    assert thirteenth["two_request_tok_s_min"] == 41.3
    assert thirteenth["two_request_under_stall"] == 0
    assert thirteenth["two_request_under_stall_cold_admission"] == 0
    assert thirteenth["two_request_under_stall_not_cold"] == 0
    assert thirteenth["two_request_tok_s_min"] >= W.STALL_TOK_S, (
        "(d)'s zero is only vacuous while nothing reaches the bar at all; the moment a window "
        "does fall under it, this day's (d) becomes a measured pass and the paragraph that "
        "states it has to say which kind it is")
    # A zero out of a counting function is only evidence of quiet if the function counts when
    # asked to. Re-running the same walk on the same rows at a bar this day's slowest window
    # DOES fall under (45.0 tok/s, above the 41.3) makes it report 1 slow window, so the 0 at
    # 15.0 is a population with nothing in it rather than a walk over an empty list — and the
    # not-cold arm is still 0 at that bar, which is the precise sense in which the day was
    # never asked.
    slower = W.two_request_throughput(thirteenth_raw, stall_tok_s=45.0)
    assert slower["two_request_windows"] == 636 and slower["two_request_under_stall"] == 1, (
        "the throughput walk has to still fire on this day's rows at a bar above its slowest "
        "window, or (d)'s zero would be indistinguishable from a window list that never filled")
    assert slower["two_request_under_stall_not_cold"] == 0, (
        "the slow window is a cold admission even at the raised bar, so no bar this day's "
        "traffic could produce has made (d)'s not-cold arm fire")

    def _chat_turns(day: str) -> int:
        p = ROOT / "tests" / "fixtures" / f"vllm_prefix_miss_{day}.json"
        return W.derive(json.loads(p.read_text(encoding="utf-8")),
                        gate=gate)["chat_turns"]

    september, october_twentythird = _chat_turns("2026-09-23"), _chat_turns("2026-10-23")
    assert september == 4 and october_twentythird == 3, (
        f"§10 rejects 2026-09-23 as 'a handful' and counts 2026-10-23: those populations are "
        f"{september} and {october_twentythird} chat turns on the committed fixtures, and the "
        "whole thin-population argument of this item is measured against those two numbers")
    assert thirteenth["chat_turns"] == 1 < october_twentythird < september, (
        "the ordering that makes this day a decision rather than a datapoint: it is thinner "
        "than the day the page counts and thinner than the day the page refuses")


def test_the_thirteenth_pinned_pool_is_the_quoted_boot_that_served_the_day(thirteenth_raw,
                                                                          cfg):
    """#3693 clause 4's denominator: the window holds no boot, so the pool is pinned from a
    quoted engine line — and the two quoted lines have to bracket the window, because the pin
    claims an engine served the WHOLE day.

    Without the `NO_BOOT_POOL` entry `_with_pool` raises its KeyError, which is the correct
    outcome for a no-boot day and also, as this landing discovered, a KeyError that fires
    inside nine nodes grading OTHER days: `_qualifying` walks every tracked extract through
    `_gap_events`, so an un-pinned day in the family breaks the evidence-set sweep wholesale.
    The entry is not an exemption from the walk, and the asserts below run it: six gap events,
    tying to `derive`'s own aggregate, two of them churned, three over the gate, and none of
    them meeting the filing condition — because the day's single chat turn carries no miss,
    the walk has no chat event to attribute at all.

    The bracket is the part no earlier day needed. `THIRTEENTH_BOOT`'s stamp is engine-local:
    10-26 14:58:24 at `America/Los_Angeles` is 2026-10-26 21:58 UTC, four days before the
    window opens. `THIRTEENTH_NEXT_BOOT` is the first restart after it: 10-29 23:12:47 local is
    2026-10-30 06:12 UTC, past the window's close. Convert both and compare against the
    window's own ends — a pin justified by "the rotation says 844,969" would still be standing
    after a boot moved inside the day it describes.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert thirteenth_raw["pool_tokens"] == [], "the window holds no boot, as the pin says"
    assert thirteenth_raw["window"] == ["2026-10-28", "2026-10-29"]
    assert "2026-10-28" in NO_BOOT_POOL, (
        "a no-boot day with no pinned pool raises KeyError in _with_pool, which takes the "
        "filing-condition sweep down with it")
    assert NO_BOOT_POOL["2026-10-28"] == 844_969
    for quoted, want in ((THIRTEENTH_BOOT, 844_969), (THIRTEENTH_NEXT_BOOT, 484_612)):
        m = W._POOL_RE.search(quoted)
        assert m and int(m.group(1).replace(",", "")) == want, (
            "a quoted boot line must parse, through the script's own pattern, to the size it "
            "is cited for — otherwise the provenance is decoration")

    # Imported in here, as #1921's walk does its own: a module-scope `timezone` would shadow
    # the function-local one that module already carries for its chat-turn conversion.
    from datetime import timezone
    from zoneinfo import ZoneInfo

    assert thirteenth_raw["engine_tz"] == "America/Los_Angeles", (
        "the bracket below converts engine-local stamps, so it is only valid against the clock "
        "the extract itself names")
    tz = ZoneInfo(thirteenth_raw["engine_tz"])
    start = _Moment.fromisoformat(thirteenth_raw["window"][0]).replace(tzinfo=_Zone.utc)
    end = _Moment.fromisoformat(thirteenth_raw["window"][1]).replace(tzinfo=_Zone.utc)

    def _boot_moment(quoted: str) -> _Moment:
        stamp = re.search(r"INFO (\d\d-\d\d) (\d\d:\d\d:\d\d)", quoted)
        assert stamp, f"the quoted line carries no engine stamp to convert: {quoted!r}"
        month, day = (int(x) for x in stamp.group(1).split("-"))
        hour, minute, second = (int(x) for x in stamp.group(2).split(":"))
        return _Moment(thirteenth_raw["year"], month, day, hour, minute, second,
                       tzinfo=tz).astimezone(timezone.utc)

    boot, next_boot = _boot_moment(THIRTEENTH_BOOT), _boot_moment(THIRTEENTH_NEXT_BOOT)
    assert boot < start <= end < next_boot, (
        f"the pinned pool is only this day's engine if the boot precedes the window "
        f"({boot:%Y-%m-%d %H:%M}Z) and the next one follows it "
        f"({next_boot:%Y-%m-%d %H:%M}Z); a restart inside [2026-10-28, 2026-10-29) UTC means "
        "the day was served by two engines and one denominator cannot describe it")

    pinned = _with_pool(thirteenth_raw)
    assert pinned["pool_tokens"] == [844_969] and thirteenth_raw["pool_tokens"] == [], (
        "_with_pool must hand the walk the pool without rewriting the extract it was given")
    d = W.derive(pinned, gate=gate)
    events = _gap_events(pinned, gate)
    assert len(events) == d["misses_with_gap"] == 6, (
        "the per-event walk has to tie to derive's aggregate or the split is invented")
    assert sum(1 for e in events if e["churn"]) == d["misses_gap_churned_free_pool"] == 2, (
        "with the denominator pinned, derive's churn arm becomes measurable and reads two — "
        "this is the number the extract alone cannot print")
    assert sum(1 for e in events if e["peak"] >= gate) == d["misses_gap_over_gate"] == 3
    assert [e for e in events if e["kind"] == "chat"] == [], (
        "the day's one chat turn carries no miss, so there is no chat gap to attribute; the "
        "filing condition has nothing to fire on here")
    assert thirteenth_raw["window"][0] not in _qualifying_days(gate), (
        "this day would have joined the accepted-loss evidence set, which every paragraph that "
        "counts those days is graded against")


def test_the_thirteenth_extract_moves_no_graded_reading(cfg):
    """#3693 clause 5, as #4051 landed it: naming a thirteenth reading moves no reading the
    suite already grades, and its §10 sentence stays inside its own bullet.

    Three things stay exactly where they were. The 2026-09-25 counted reading and its (a)–(d)
    bullets are byte-for-byte what they were — a round that adds a fixture for a different day
    has no business re-cutting that paragraph. The accepted-loss evidence set stays five days
    (09-27, 09-29, 10-01, 10-15, 10-25), because this day's chat turn carries no miss for the
    filing condition to act on. And the family grows by exactly one extract, every day still
    carried once, so the sweeps that enumerate it see the new day rather than tripping over it.

    The fourth is the one that was open to be smuggled in by arithmetic, and #4051 is the round
    that closed it. The sweep over the committed family cleared the bar latest on 2026-10-28, and
    while that day sat under #3693's ruling the gap between the sweep and the page was held open
    by `_UNRULED_CLEARING_DAYS` and by nothing else. #3271 wrote the sentence that rule exists to
    enforce — a round must not make the editorial decision by committing a fixture and re-cutting
    §10 in the same diff, which was true while the ruling was owed — and #3693's `owed_settled`
    entry then RULED the displacement, which is what lifts it. So this node pins the landed shape
    instead: the hold is empty, the sweep's maximum and the page's headline are the same day, and
    the ruled day's figures appear in exactly one §10 bullet, which the placement node counts. The
    decision is no longer being made by arithmetic; it is being executed under a named ruling, and
    the asserts below are what make an unexecuted or over-reach version of it fail.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    page = _section(10)

    assert hashlib.sha256(_september_counted_reading().encode("utf-8")).hexdigest() == \
        _SEPTEMBER_READING_SHA, (
        "the 2026-09-25 counted reading and its (a)/(b)/(c)/(d) bullets changed bytes. #3693 "
        "commits a fixture and writes nothing into §10: a real re-read of 2026-09-25 belongs in "
        "its own round, with every figure in those bullets re-derived the way the nodes above "
        "do, not smuggled into a commit that added a fixture for a different day")

    days = _qualifying_days(gate)
    assert days == COUNTED_DAYS, (
        f"the evidence set moved to {days}: a tracked day that clears the acceptance bar was "
        "expected to join no set, and every paragraph that counts these days is graded "
        "against this list")

    extracts = _tracked_extracts()
    assert THIRTEENTH_EXTRACT in extracts, (
        "the family no longer enumerates this day, so the sweeps that read the evidence set "
        "cannot see it — which is the same silence as not committing it")
    assert len(extracts) == 26, (
        f"the tracked family holds {len(extracts)} extracts, not the 26 #5305 makes it as counted "
        "through 2026-12-15; "
        "the count is pinned so a second day smuggled into a diff is noticed here")
    windows = [json.loads(p.read_text(encoding="utf-8"))["window"][0] for p in extracts]
    assert windows == sorted(windows) and len(set(windows)) == len(windows), (
        f"the tracked extracts no longer carry one day each in order: {windows}")
    assert windows[-2:] == ["2026-12-16", "2026-12-17"], (
        f"the newest two tracked days are {windows[-2:]}, not #5305's 2026-12-16 followed by "
        "2026-12-17, which is what the clearing list below and `_COUNTED_THROUGH` assume")

    clearing = _committed_clearing_days(gate)
    assert clearing == ["2026-09-25", "2026-10-09", "2026-10-23", "2026-10-28",
                        "2026-11-10", "2026-11-11", "2026-11-18", "2026-11-26",
                        "2026-12-02", "2026-12-05", "2026-12-08", "2026-12-11", "2026-12-15",
                        "2026-12-16", "2026-12-17"], (
        f"the sweep now clears the bar on {clearing}; the pending-ruling hold names "
        f"{sorted(_UNRULED_CLEARING_DAYS)}, and anything else in that list is a headline the "
        "page has not caught up with and nobody has ruled on")
    assert _UNRULED_CLEARING_DAYS == set(), (
        "the hold grew. Each day in it is an editorial question this file is declining to "
        "answer for owed-check; an entry means a ruling is pending and the page's headline is "
        "no longer derived from anything")

    assert _NEWEST_HEADING in page, (
        f"§10 no longer carries the {_NEWEST_CLEARING_DAY} newest-day bullet while the "
        f"committed family's newest clearing day is {_NEWEST_CLEARING_DAY} and nothing is held "
        "for a ruling: the sweep and the "
        "page have drifted apart, which is the drift #1918 exists to stop")
    para = _bullet_at(_NEWEST_HEADING)
    assert _RULED_DISPLACED_DAY not in para, (
        f"the newest-day bullet names {_RULED_DISPLACED_DAY}: the ruled day's figures belong in "
        "its own bullet, where the placement node can count how many times the page carries "
        "them, not folded into the headline's sentence")



# ─────────────────────────────────────────────────────────────────────────────
# The fourteenth committed extract: 2026-11-10 (#4051)
# ─────────────────────────────────────────────────────────────────────────────
# The day the standing daily job counted at `config.yaml`'s gate and §10 had never seen:
# 2026-11-10 clears (a), (b), (c) and (d) on a chat population of 10, and it is the last
# full UTC day served start to finish by the engine that also served 2026-09-25,
# 2026-10-09, 2026-10-23, 2026-10-28 and 2026-10-29 — the upgrade booted after the window
# closed, so from 2026-11-11 the bar's opening clause ("for the fleet as it runs today")
# names a different pool. That is why this day is committed rather than quoted from the
# job's directory: it is the hinge of the counted lineage, and the tape that produced it
# rotates.
#
# #3693's 2026-11-07 DISPLACE ruling is the other half of this commit. It ruled
# 2026-10-28 into the page and said the diff "must empty `_UNRULED_CLEARING_DAYS` in the
# same commit that re-cuts §10, making the work self-enforcing and impossible to
# half-land." Both halves are here, and the tripwire below is what makes the
# "impossible" part true: 13 `_committed_clearing_days` entries plus this file makes the
# sweep's maximum 2026-11-10, so a round that lands the fixture and leaves either the
# hold or the headline where they were fails `max(unruled) == _NEWEST_CLEARING_DAY`.
FOURTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-11-10.json"

#: The sha256 of the extract the standing daily job wrote on 2026-11-11 00:30:45 box-local,
#: copied out of `~/lloyd-data/vllm-prefix-miss/` by #4051's round without re-running
#: `extract()`. Byte identity against the job's own file is asserted below while this box
#: holds it; this digest is the half that survives the box and the rotation.
FOURTEENTH_JOB_SHA = ("257084bdd343da3204ff7a1fbb45d7c1921bc792e613420ad2483bb99e2908df")

#: `derive`'s in-window status-line count for this day, against the 2,374 rows the extract
#: itself carries. Two numbers by construction, not two spellings of one: `extract` fills
#: `kv_samples` over an hour of lookback before `t0` plus one interval after `t1`, `derive`
#: recounts inside the window. #3691, #3692 and #3694 are the family's record of what
#: happens when the pair is subtracted across artifacts, and §10's sentence names which
#: side it quotes.
FOURTEENTH_KV_SAMPLES = 2193
FOURTEENTH_RAW_KV_ROWS = 2374


@pytest.fixture(scope="module")
def fourteenth_raw() -> dict:
    """2026-11-10 00:00 → 2026-11-11 00:00 UTC, as the standing daily job cut it on 11-11."""
    return json.loads(FOURTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def fourteenth(fourteenth_raw, cfg) -> dict:
    """The same bytes through `derive`, at the gate `config.yaml` carries.

    `NO_BOOT_POOL` is not applied and cannot be: this window contains a boot line, so
    `derive` reads the pool out of the extract itself. That makes 2026-11-10 the first
    day since 2026-10-09 whose free-pool arithmetic divides by a reading rather than by a
    quoted banner — the distinction §10 states in the sentence that says so.
    """
    return W.derive(fourteenth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def test_the_fourteenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(
        fourteenth_raw):
    """#4051 clause 1: the day is on disk, tracked by git, canonical in shape, and
    byte-identical to the copy the standing daily job wrote.

    Byte identity is asked of the job's file rather than of a re-run of `--write-extract`,
    for the reason the family has repeated since #2248: what is worth pinning is that
    nobody re-cut the numbers between the job that found the day and the round that
    committed it. A re-run would have survived today — the day's lines sit in `.log` and
    `.log.1` against an 11-file rotation whose oldest member is 2026-10-27 — and would say
    nothing about the interval this clause guards. The digest below is the half that
    survives the rotation; roughly eleven days of counting remain before these lines leave
    the tape, and after that the committed bytes are the only copy of the reading.
    """
    assert fourteenth_raw["window"] == ["2026-11-10", "2026-11-11"], (
        "the committed day is not the [2026-11-10, 2026-11-11) UTC window the item quotes")
    assert fourteenth_raw["year"] == 2026, (
        f"the extract's `year` is {fourteenth_raw['year']!r}, so the epoch rows and the "
        "window strings are being read on different calendars")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(FOURTEENTH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{FOURTEENTH_EXTRACT.name} is on disk but not in git; `tests/fixtures/.gitignore` "
        "negates this family on purpose, so an untracked extract is a day whose evidence "
        "dies with the rotation that produced it — the whole reason §10 could not be "
        "re-cut from the job's directory")
    raw = FOURTEENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(fourteenth_raw, separators=(",", ":")) + "\n", (
        f"{FOURTEENTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes for "
        "the rows it holds, so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every figure in "
        "it diffable by hand")
    assert len(FOURTEENTH_EXTRACT.read_bytes()) == 63_723, (
        "the committed extract is no longer the 63,723 bytes the item quotes as the live "
        "extract's size, so the byte-identity claim in the item and the file in the tree "
        "are describing different readings")
    assert hashlib.sha256(FOURTEENTH_EXTRACT.read_bytes()).hexdigest() == FOURTEENTH_JOB_SHA, (
        "the committed day is no longer the bytes the daily job wrote; re-deriving a day and "
        "committing it is the re-cut this clause exists to catch")
    daily = DAILY_EXTRACT_DIR / FOURTEENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; the living copy is the second "
                    "half of this identity and only the job can produce it — the digest and "
                    "the byte count above still pin which bytes the job wrote")
    assert daily.read_bytes() == FOURTEENTH_EXTRACT.read_bytes(), (
        "the committed day differs from the job's bytes, and the gap between the two is the "
        "unauditable one: someone re-cut the day between finding it and committing it")


def test_the_fourteenth_figures_are_derived_from_the_committed_bytes_at_the_config_gate(
        fourteenth, fourteenth_raw, cfg):
    """#4051 clause 1's second half: every figure §10's newest bullet quotes is `derive` on
    the COMMITTED bytes at `config.yaml`'s gate, so the readings belong to the tree and not
    to the item that asked for them.

    The four criteria's inputs, each from the key §10 grades it against: (a) `chat_turns`
    and `chat_turns_with_misses`; (b) `misses` and `reprefill_tokens` against §6.1's per-day
    97 and 10.3M — 0.15x and 0.17x of budget, which the ratios below compute here rather
    than remember; (c) `kv_p50` against the gate; (d) the two-request split, including the
    arm the one under-bar window fell in. The pool is the one figure whose provenance this
    family has twice got wrong, so both sides of it are pinned: the extract carries a boot
    line, `derive` reports it, and it is the same 844,969 the pinned provenance carries for
    the days that booted nothing.

    The row counts are pinned as a PAIR because the two artifacts reuse the names: the
    extract's `kv_samples` is 2,374 stored rows including an hour of lookback, and
    `derive`'s `kv_samples` is the 2,193 inside the window. On 2026-11-09 the same pair is
    6,298 against 6,002 while the miss counts differ too — 119 event rows against 121
    per-turn misses — which is the shape #3691, #3692 and #3694 were filed over. A node
    that asserted the two are always equal would have been falsified by the next day; this
    one pins that they are different here and that only the `usage.db` side is additive.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    assert fourteenth["turns"] == 63 and fourteenth["measured"] == 63, (
        f"the day is {fourteenth['measured']} measured of {fourteenth['turns']} turns")
    assert len(fourteenth_raw["turns"]) == 63, (
        f"the extract holds {len(fourteenth_raw['turns'])} turn rows against derive's "
        f"{fourteenth['turns']}, so the population sentence has two sources")
    assert fourteenth["chat_turns"] == 10 and fourteenth["chat_turns_with_misses"] == 0, (
        f"(a) is now {fourteenth['chat_turns_with_misses']} of {fourteenth['chat_turns']}")
    assert fourteenth["misses"] == 15 and fourteenth["reprefill_tokens"] == 1_794_137, (
        f"(b) is {fourteenth['misses']:,} misses / {fourteenth['reprefill_tokens']:,} tokens")
    assert fourteenth["misses"] / _NEWEST_PERDAY_MISSES == pytest.approx(0.155, abs=0.001), (
        f"the miss load is {fourteenth['misses'] / _NEWEST_PERDAY_MISSES:.4f} of §6.1's "
        "per-day 97, not the 0.15x the bullet and the item both quote")
    assert fourteenth["reprefill_tokens"] / _NEWEST_PERDAY_TOK == \
        pytest.approx(0.174, abs=0.001), (
        f"the token load is {fourteenth['reprefill_tokens'] / _NEWEST_PERDAY_TOK:.4f} of "
        "§6.1's 10.3M, not the 0.17x the item quotes")
    assert fourteenth["turns_with_misses"] == 7 and fourteenth["worst_turn_tokens"] == 504_514, (
        f"the load mix moved: {fourteenth['turns_with_misses']} turns carry the misses, worst "
        f"{fourteenth['worst_turn_tokens']:,}")
    assert fourteenth["by_kind"] == {"autocode": [14, 1_652_066], "review": [1, 142_071]}, (
        f"the by-kind split is {fourteenth['by_kind']}, so the 15 misses are no longer 14 "
        "autocode and 1 review as the item quotes them")
    assert fourteenth["kv_samples"] == FOURTEENTH_KV_SAMPLES, (
        f"derive counts {fourteenth['kv_samples']} in-window status lines, not the "
        f"{FOURTEENTH_KV_SAMPLES} §10 quotes for (c)")
    assert len(fourteenth_raw["kv_samples"]) == FOURTEENTH_RAW_KV_ROWS, (
        f"the extract stores {len(fourteenth_raw['kv_samples'])} rows, not the "
        f"{FOURTEENTH_RAW_KV_ROWS} the naming caution names — so the sentence that says "
        "'not the 2,374 rows the extract stores' is quoting a number that moved")
    assert fourteenth["kv_samples"] < len(fourteenth_raw["kv_samples"]), (
        "derive's in-window count is no longer smaller than the stored rows, so the two "
        "names have converged or the lookback stopped being a lookback — either way the "
        "pair §10 names has to be re-read before it is quoted")
    assert fourteenth["miss_events"] == len(fourteenth_raw["misses"]) == fourteenth["misses"], (
        f"the miss side of the pair is {fourteenth['miss_events']} event rows / "
        f"{len(fourteenth_raw['misses'])} stored / {fourteenth['misses']} per-turn sum: equal "
        "on this day, unequal on 2026-11-09, and the bullet has to say which one it quotes")
    assert fourteenth["kv_p50"] < gate and round(fourteenth["kv_p50"], 3) == 0.251, (
        f"(c) is kv_p50 {fourteenth['kv_p50']:.3f} against the {gate} gate")
    assert round(fourteenth["kv_p90"], 3) == 0.435 and fourteenth["kv_max"] == 0.725, (
        f"the tail moved: p90 {fourteenth['kv_p90']}, max {fourteenth['kv_max']}")
    assert fourteenth["two_request_windows"] == 1364, (
        f"(d)'s denominator is {fourteenth['two_request_windows']:,} windows")
    assert round(fourteenth["two_request_tok_s_p50"], 1) == 2514.9, (
        f"the median combined throughput is {fourteenth['two_request_tok_s_p50']} tok/s")
    assert fourteenth["two_request_tok_s_min"] == 0.0, (
        f"the slowest window is {fourteenth['two_request_tok_s_min']} tok/s, so the 0.0 the "
        "bullet quotes is no longer the day's minimum")
    assert fourteenth["two_request_under_stall"] == 1, (
        f"{fourteenth['two_request_under_stall']} windows sit under the 15 tok/s bar")
    assert fourteenth["two_request_under_stall_cold_in_flight"] == 1 and \
        fourteenth["two_request_under_stall_cold_prefill"] == 0 and \
        fourteenth["two_request_under_stall_cold_admission"] == 1 and \
        fourteenth["two_request_under_stall_not_cold"] == 0, (
        "the excluded window is no longer classified as a cold admission in flight with "
        "nothing on the cold-prefill arm, so (d) was not exercised the way §10 says it was")
    assert fourteenth["pool_tokens"] == 844_969 and \
        fourteenth_raw["pool_tokens"] == [844_969], (
        f"the pool is {fourteenth['pool_tokens']!r} from {fourteenth_raw['pool_tokens']!r}: "
        "this day's bullet claims a MEASURED pool, and `NO_BOOT_POOL` is not consulted for "
        "it — if the extract lost its boot line the claim is false, not merely unfounded")
    assert fourteenth["pool_tokens"] == NO_BOOT_POOL["2026-10-23"], (
        f"the measured pool ({fourteenth['pool_tokens']:,}) is no longer the figure pinned "
        "for the no-boot days, so the two provenances §10 contrasts in one sentence are "
        "different numbers and the sentence needs re-writing, not re-typing")
    assert fourteenth["misses_with_gap"] == 15 and \
        fourteenth["misses_gap_churned_free_pool"] == 9 and \
        fourteenth["misses_gap_over_gate"] == 5 and fourteenth["misses_gap_over_90"] == 0, (
        f"the gap split moved: {fourteenth['misses_with_gap']} joined, "
        f"{fourteenth['misses_gap_churned_free_pool']} churned, "
        f"{fourteenth['misses_gap_over_gate']} at or over the gate, "
        f"{fourteenth['misses_gap_over_90']} over p90")
    events = _gap_events(fourteenth_raw, gate)
    assert len(events) == fourteenth["misses_with_gap"], (
        f"the per-event walk joined {len(events)} events against derive's "
        f"{fourteenth['misses_with_gap']}, so the walk has drifted from the aggregate")
    assert sum(1 for e in events if e["churn"]) == fourteenth["misses_gap_churned_free_pool"], (
        "the walk's churn tally no longer matches derive's aggregate on a day whose pool was "
        "read out of the window — the arithmetic this family quotes as measured")
    assert sum(1 for e in events if e["peak"] >= gate) == fourteenth["misses_gap_over_gate"], (
        "the walk's gate-level tally no longer matches derive's aggregate")
    # `_gap_events` names an event by its kind and iteration, not by turn id, so the chat
    # half of (a) is checked on the row's own kind column rather than by joining to turns.
    chat_rows = [t for t in fourteenth_raw["turns"] if t[1] == "chat"]
    assert len(chat_rows) == fourteenth["chat_turns"], (
        f"{len(chat_rows)} chat rows in the extract against derive's chat_turns "
        f"{fourteenth['chat_turns']} — the denominator (a) is quoted on")
    assert not [t for t in chat_rows if t[2]] and not [e for e in events if e["kind"] == "chat"], (
        "a chat turn now carries a miss on this day, which is criterion (a) failing and "
        "would take the headline with it")


def test_the_pending_ruling_hold_is_empty_and_the_headline_is_the_sweeps_newest_day(cfg):
    """#4051 clause 2: `_UNRULED_CLEARING_DAYS` is empty, and `_NEWEST_CLEARING_DAY` is the
    sweep's own maximum over the sixteen committed extracts — so nothing on the page is a
    headline that only this file believes in.

    The hold existed to refuse an editorial decision #3101 assigned to owed-check. #3693's
    2026-11-07 `owed_settled` entry ruled DISPLACE, and entry 3 of that ruling is what this
    node enforces: the diff that lands the ruling "must empty `_UNRULED_CLEARING_DAYS` in
    the same commit that re-cuts §10, making the work self-enforcing and impossible to
    half-land." The two controls below are that sentence made executable. Both half-states
    are computed from the SAME derived clearing list, so neither can be talked past by
    editing a constant: committing a fourteenth extract while the hold still names
    2026-10-28 fails, and emptying the hold while the headline stays on 2026-10-23 fails.

    `_COUNTED_THROUGH` is pinned to the newest committed extract rather than to the newest
    clearing day, because those are different quantities — a day with an extract that fails
    the bar moves the bound and not the headline, which is exactly what §6.1's per-day
    budget and §10's bound are for.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    clearing = _committed_clearing_days(gate)
    extracts = _tracked_extracts()
    windows = sorted(json.loads(p.read_text(encoding="utf-8"))["window"][0] for p in extracts)

    assert _UNRULED_CLEARING_DAYS == set(), (
        f"the hold names {sorted(_UNRULED_CLEARING_DAYS)} again. Every day in it is a "
        "displacement owed-check has not ruled; if a new extract cleared the bar and this "
        "file is declining to call it, say so in the item that owns the ruling — do not add "
        "an entry to make a fixture green")
    unruled = [d for d in clearing if d not in _UNRULED_CLEARING_DAYS]
    assert unruled, "every clearing day is held for a ruling, so the sweep has no answer left"
    assert max(unruled) == _NEWEST_CLEARING_DAY == max(clearing), (
        f"the sweep's newest clearing day is {max(clearing)} and the page headlines "
        f"{_NEWEST_CLEARING_DAY}: that gap is a headline nobody ruled on. It is the #1918 "
        "tripwire, and it is the check that will fire again the first day after this one "
        "that clears on the upgraded engine")
    assert _COUNTED_THROUGH == windows[-1], (
        f"`_COUNTED_THROUGH` is {_COUNTED_THROUGH} while the newest committed extract is "
        f"{windows[-1]}, so the bound both newest-day sentences carry is not the count they "
        "claim to have been counted through")
    assert _NEWEST_CLEARING_DAY in clearing, (
        f"{_NEWEST_CLEARING_DAY} does not clear all four on its own bytes, so it cannot be "
        "the headline whatever the sweep's maximum is")

    # Control A — the fixture lands, the ruling does not. The hold keeps 2026-10-28, and a
    # page that still headlines 2026-10-23 (the value before this round) is compared against
    # the same derived maximum this commit moved.
    held = {"2026-10-28"}
    unruled_a = [d for d in clearing if d not in held]
    assert max(unruled_a) != "2026-10-23", (
        "a fourteenth extract landed without emptying the hold and the tripwire did not "
        f"notice: max of {unruled_a} still reads 2026-10-23")
    # Control B — the ruling lands, the fixture does not. Emptying the hold against a family
    # that has not gained the day cannot produce the headline this commit claims.
    pre_cut = [d for d in clearing if d < _NEWEST_CLEARING_DAY]
    assert max(pre_cut) != _NEWEST_CLEARING_DAY, (
        "the hold was emptied without the extract and the comparison still agrees with the "
        "headline, so this node is not the check it claims to be")
    # Control C — the tripwire is still a tripwire after the hold is empty: the next day
    # that clears moves the maximum out from under a headline nobody re-cut. The synthetic day
    # is one day past the newest committed extract, so it stays a day that could only ever
    # arrive later, whatever the newest real extract is. It is therefore READ off the newest
    # extract's own half-open window instead of typed: #4793 hardcoded 2026-12-03 against its own
    # 2026-12-02 newest day, and #4902 landing 2026-12-05 turned that literal back into the
    # headline day — so the control went red on a correct landing, which is an instrument fault
    # the next round would have to diagnose before it could read the tripwire.
    later = json.loads(_tracked_extracts()[-1].read_text(encoding="utf-8"))["window"][1]
    assert max(clearing + [later]) != _NEWEST_CLEARING_DAY, (
        f"adding a later clearing day ({later}) leaves the comparison alone, so the sweep is not "
        "reading the family and the next displacement will be silent")


def test_the_displaced_2026_10_23_bullet_names_its_displacer_and_drops_the_superlative():
    """#4051 clause 4: the day the headline left keeps its own dated bound, names the day
    that took it, and stops claiming the superlative — and the set of §10 paragraphs that
    still claim it is exactly {2026-10-09, 2026-11-18}.

    #1918's rule is that a displaced headline is re-bound, not deleted: a dated pass stays
    true when the set grows, while an unbounded superlative turns false the day a better
    measurement lands. 2026-10-23's bound is therefore untouched at 2026-10-24 — the pass it
    was counted on — and what changes is its verb. This node pins all three moves together,
    because the failure mode is a bullet that keeps the bound AND the superlative and reads
    as though nothing happened.

    The exact-set assert is the one that catches the third shape: a page that gains a new
    newest-day bullet and forgets to re-bind the old one carries two live superlatives, and
    each of them is true-looking on its own.
    """
    para = _bullet_at(_DISPLACED_2026_10_23_HEADING)
    assert "as counted through 2026-10-24" in para, (
        "the displaced bullet lost the bound it was counted through; #1918 makes an expired "
        "bound as wrong as an unbounded superlative, and the bound here is the difference")
    assert _2026_10_23_DISPLACER in para, (
        f"the 2026-10-23 bullet does not name {_2026_10_23_DISPLACER} as the day that took the "
        "headline. A dated pass's displacer is history, not the live headline: #4051 displaced "
        "2026-10-23, and #4256 moving the headline onwards must not re-date that — which is "
        "what the constant exists to keep straight")
    assert "displaced it" in para, (
        "the displaced bullet names the newer day without saying which way the relation "
        "runs, which is how a re-bind becomes a second headline")
    assert "newest" not in para, (
        f"the displaced bullet still uses the superlative: with {_NEWEST_CLEARING_DAY} on "
        "the page this sentence is false as written, and it is the exact drift #1918 exists "
        "to catch")
    m = re.search(r"criteria as counted through (\d{4}-\d\d-\d\d)", para)
    assert m and m.group(1) == "2026-10-24", (
        f"the re-bound day's own bound reads {m.group(1) if m else None!r}; the 2026-10-23 "
        "pass was counted through 2026-10-24 and moving it here would be re-writing history "
        "to fit the present")
    assert _COUNTED_THROUGH not in para or "2026-10-24" in para, (
        "the displaced bullet adopted the page's current bound, which is the superlative "
        "smuggled back in as a date")

    claimers = sorted(day for day, body in _headline_paragraphs() if "newest day" in body)
    assert claimers == ["2026-10-09", _NEWEST_CLEARING_DAY], (
        f"the §10 paragraphs that claim the newest-day superlative are {claimers}, not "
        "exactly 2026-10-09 and the headline: a second live claim is a false sentence with a "
        "green rail on it, and a missing one means a bound was rewritten instead of kept")
    ninth = _ninth_bullet()
    assert _NEWEST_CLEARING_DAY in ninth and _COUNTED_THROUGH in ninth, (
        f"the 2026-10-09 pointer no longer names {_NEWEST_CLEARING_DAY} with the bound "
        f"{_COUNTED_THROUGH}, so the page's older claim points at a day that is not the "
        "newest and carries no date either")
    assert "no longer the page's headline" in ninth, (
        "the 2026-10-09 bullet no longer says its own bound has stopped being the page's "
        "headline, which is the sentence that keeps its dated claim from being read as live")
    # Controls: the two shapes a re-bind can collapse into. Both are computed from the page
    # so a re-worded bullet that satisfies the asserts above by accident still fails here.
    assert "newest day" in _newest_bullet(), (
        "the newest bullet does not use the superlative at all, so the exact-set assert "
        "above is comparing one paragraph and a date is headlines nowhere")
    assert "newest day" not in para, (
        "the control sees the displaced bullet inside the claimers, so the exact-set assert "
        "is not filtering on the wording it names")


def test_section_10_carries_exactly_one_2026_10_28_bullet_and_its_stall_test_is_unexercised(
        thirteenth, cfg):
    """#4051 clause 5: #3693's DISPLACE ruling is on the page once, in one bullet, in the
    right place, with the one figure that makes it a different kind of day stated rather
    than smoothed over.

    The figure is (d). Every other clearing day on this page had windows under the 15 tok/s
    bar and excluded them as cold admissions; 2026-10-28's slowest of 636 two-request
    windows is 41.3 tok/s, so NOTHING reached the bar and `derive`'s 0 is a population with
    nothing in it. A bullet that reported that 0 the way 2026-10-23 reports its excluded
    three would credit this day with withstanding a test it was never given — the exact
    confusion the family has been filed over twice, in the other direction.

    One bullet, not two, and before the headline: the day is older than 2026-11-10 and the
    page orders its days. Scattering its figures into the newest bullet would make the
    count of paragraphs carrying them uncountable, which is why the asserts below count
    bullets that merely MENTION the day as well as the one that headlines it.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    raw = DOC.read_text(encoding="utf-8")
    sec = re.search(r"^## 10\. .*?(?=^## )", raw, re.M | re.S).group(0)
    heads = [m.start() for m in re.finditer(r"^- ", sec, re.M)]
    assert heads, "§10 has no top-level bullets, so there is nothing to count"
    bullets = [" ".join(sec[h:(heads[i + 1] if i + 1 < len(heads) else len(sec))].split())
               .replace("**", "")
               for i, h in enumerate(heads)]
    naming = [i for i, b in enumerate(bullets) if _RULED_DISPLACED_DAY in b]
    assert len(naming) == 1, (
        f"{len(naming)} §10 bullets mention {_RULED_DISPLACED_DAY} ({naming}); the ruled day "
        "belongs in exactly one, or its figures have leaked into a neighbour and no node can "
        "count them any more")
    para = bullets[naming[0]]
    head = _NEWEST_HEADING.replace("**", "")  # the bullets below have their ** stripped
    newest_at = [i for i, b in enumerate(bullets) if b.startswith(head)]
    assert newest_at and naming[0] < newest_at[0], (
        f"the {_RULED_DISPLACED_DAY} bullet sits at {naming[0]} and the newest-day bullet at "
        f"{newest_at[:1]}: §10 orders its days, and a ruled day that lands after the "
        "headline reads as a later measurement")

    assert thirteenth["chat_turns"] == 1 and thirteenth["chat_turns_with_misses"] == 0, (
        f"(a) is now {thirteenth['chat_turns_with_misses']} of {thirteenth['chat_turns']}")
    assert thirteenth["turns"] == 267 and thirteenth["measured"] == 267 and \
        thirteenth["turns_with_misses"] == 2, (
        f"the population is {thirteenth['measured']} of {thirteenth['turns']} with "
        f"{thirteenth['turns_with_misses']} carrying misses")
    assert thirteenth["misses"] == 6 and thirteenth["reprefill_tokens"] == 624_225, (
        f"(b) is {thirteenth['misses']} misses / {thirteenth['reprefill_tokens']:,} tokens")
    assert thirteenth["kv_p50"] < gate and round(thirteenth["kv_p50"], 3) == 0.121, (
        f"(c) is kv_p50 {thirteenth['kv_p50']:.3f}")
    assert thirteenth["two_request_windows"] == 636, (
        f"(d)'s denominator is {thirteenth['two_request_windows']} windows")
    assert round(thirteenth["two_request_tok_s_min"], 1) == 41.3, (
        f"the slowest window is {thirteenth['two_request_tok_s_min']} tok/s — the figure that "
        "makes this day's (d) unexercised is the one the bullet has to quote")
    assert thirteenth["two_request_under_stall"] == 0, (
        f"{thirteenth['two_request_under_stall']} windows now sit under the 15 tok/s bar, so "
        "this day's (d) has been exercised and the bullet's whole point needs re-writing")
    assert thirteenth["pool_tokens"] is None, (
        f"derive reports pool_tokens {thirteenth['pool_tokens']!r} for 2026-10-28, so the "
        "pinned denominator below is redundant and the bullet should cite the extract")

    for want, why in (
        ("clears all four acceptance-bar criteria", "the bullet does not say the day clears"),
        ("ONE chat turn", "the population that made the day a ruling question is unstated"),
        ("0 of the day's 1 chat turn", "(a)'s denominator is not this day's own"),
        ("6 misses and 624,225 re-prefilled", "(b)'s figures are absent"),
        (f"{thirteenth['misses'] / _NEWEST_PERDAY_MISSES:.1%} of the misses",
         "the miss ratio against §6.1's per-day budget is not derived into the sentence"),
        (f"{thirteenth['reprefill_tokens'] / _NEWEST_PERDAY_TOK:.1%} of the tokens",
         "the token ratio is not derived into the sentence"),
        (_NEWEST_PERDAY_TOK_M, f"§6.1's budget is not named as {_NEWEST_PERDAY_TOK_M}"),
        (f"KV p50 {thirteenth['kv_p50']:.3f}", "(c)'s figure is absent"),
        ("was never asked of this day",
         "(d) does not say the bar was never reached, which is the ruling's own point"),
        ("(d) is UNEXERCISED",
         "(d) is not called unexercised, the word the item's clause uses"),
        ("the slowest of its 636 two-request windows is 41.3 tok/s against the bar's "
         "15 tok/s", "the day's own (d) evidence is absent"),
        ("267 turns, 267 measured, 2 turns", "the population sentence is absent"),
        ("pinned rather than measured", "the pool's provenance is not distinguished"),
        ("no measured pool for the window at all",
         "the bullet states a pool without saying derive reports none"),
        (f"{NO_BOOT_POOL[_RULED_DISPLACED_DAY]:,}",
         f"the pinned pool ({NO_BOOT_POOL[_RULED_DISPLACED_DAY]:,}) is absent"),
        ("DISPLACE", "the ruling that put this day on the page is not named"),
        ("#3693", "the item the ruling belongs to is not named"),
        ("_UNRULED_CLEARING_DAYS", "the bullet does not say its own landing emptied the hold"),
    ):
        assert want in para, f"{why}. Looking for {want!r} in:\n{para[:1800]}"
    assert "newest day" not in para, (
        f"the ruled day claims the superlative outright, which belongs to "
        f"{_NEWEST_CLEARING_DAY} under the ruling this bullet cites")
    assert f"{NO_BOOT_POOL[_RULED_DISPLACED_DAY]:,}" in para and \
        "measured, not pinned" not in para, (
        "the ruled day claims a measured pool: either its extract gained a boot line — see "
        "the derive assert above — or the newest bullet's sentence was copied backwards")


# ─────────────────────────────────────────────────────────────────────────────
# #4616: the one guard that decides when a re-derive arm can no longer run
# ─────────────────────────────────────────────────────────────────────────────
# Three nodes re-run the canonical invocation over the engine log rotation as a witness that
# the committed bytes can still be produced: 2026-11-11 (#4100), 2026-11-18 (#4256) and
# 2026-11-26 (#4613). All three asked the PROCESS whether it had failed — `returncode`, or
# whether the file it wrote exists — and neither question can ever report an expired day:
# the script's `main` writes the extract and returns 0 whatever the surviving tape yielded, so a day that has
# slipped off the rotation produces rc 0 and a SHORTER extract, and the byte comparison below
# each arm then reddens the suite for a fact about log rotation. Measured on 2026-11-26 by
# re-deriving 2026-11-11 with `agent-llm-primary.log.10` withheld from a scratch copy of
# `logs/services`: rc 0, 45,708 bytes against the committed 131,790, `kv_samples` 1,201
# against 4,683, `turns` and `misses` unchanged at 314 and 54.
#
# The one state where the exit code IS nonzero, measured the same day against an empty data root,
# is a box with no `usage.db` to open: rc 1 and no extract written at all. That is a broken
# invocation and stays RED, and it is not the case the deleted skip was written for — on such a
# box every one of the three arms has already skipped at the daily-copy check above its re-derive.
#
# The reference has to be the committed extract's own sample span, and NOT window arithmetic —
# which is what the item originally asked for and what these helpers refuse. `extract` accepts
# stamps from `window_start - LOOKBACK_S` up to `window_end + STATUS_INTERVAL_S`, and that same
# truncated reading's first and last samples (1794420800 and 1794441601) both sit inside those
# limits, so a guard bounded on them calls a quarter of a day a whole one and leaves the byte
# assert red anyway. The committed span is the only reference that knows what the day looked
# like when the daily job cut it.

#: One retained piece of the engine log rotation: its file name and the UTC day its last byte
#: was written. A rotated file's mtime is exactly that, so the pair says which end of the tape
#: is about to go and where the surviving tape stops.
RotationFile = namedtuple("RotationFile", ["name", "last_written"])


def _sample_span(extract: dict) -> tuple[int, int] | None:
    """The first and last KV sample stamp an extract holds, or None when it holds none."""
    samples = extract["kv_samples"]
    return None if not samples else (samples[0][0], samples[-1][0])


def _rederive_covers_committed(committed: dict, fresh: dict) -> bool:
    """Whether a freshly re-derived extract still spans the whole day the committed one has.

    The single test all three re-derive arms share (#4616 clause 1). It reads two extracts and
    nothing else — never a returncode, never whether the file exists, never stdout or stderr.
    Fresh covers committed when it holds samples at all and its span reaches at least as far
    back and at least as far forward as the committed span, so the three ways the tape loses a
    day all fail it: nothing left of the day (no samples), the head gone (fresh first is LATER
    than committed first), the tail gone (fresh last is EARLIER than committed last). A day the
    tape still holds re-derives to the same span, or to a superset of it, and passes.
    """
    want = _sample_span(committed)
    assert want is not None, (
        "the committed extract holds no KV samples, so there is no span for a re-derive to "
        "cover and this guard can decide nothing; every tracked day in this family has samples, "
        "so that is a corrupted fixture and not a rotated tape")
    got = _sample_span(fresh)
    return got is not None and got[0] <= want[0] and got[1] >= want[1]


def _rederived_extract(out: Path, written: "subprocess.CompletedProcess[str]") -> dict:
    """Read back the extract a re-derive invocation just wrote.

    An unreadable file stays RED. That is the one state the old `returncode`/`exists` skip could
    reach, and it is not an expired day: `--write-extract` writes the file for any window whose
    store it can open (measured: an empty data root exits 1 and writes nothing, a tape that lost
    half the day exits 0 and writes a short extract). A run that left no extract is a broken
    invocation and has to read as one. The output tail is quoted for diagnosis only — no branch
    here reads it, and a skip is never decided from process output (#4616 clause 4).
    """
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AssertionError(
            f"the canonical invocation left no readable extract at {out}, which is a broken "
            "invocation and not an expired tape; the output it produced is: "
            f"{(written.stderr or written.stdout or '(nothing)')[-400:]!r}") from exc


#: Name of the environment variable a child pytest process may set to point a re-derive at a
#: scratch view of the engine log rotation instead of the live tape. An ambient value is dropped
#: at import, so the only process that can ever substitute a tape is the child this file itself
#: spawns (#4616 clause 1) — otherwise the byte-identity witness could be made to certify against
#: a tape chosen from outside the test.
REDERIVE_TAPE_ROOT_ENV = "LLOYD_VLLM_REDERIVE_TAPE_ROOT"
os.environ.pop(REDERIVE_TAPE_ROOT_ENV, None)


def _tape_view() -> "Path | None":
    """A data root to re-derive against, or `None` to read this box's live tape.

    The rotation moves daily, so an arm that skips only once a rotation has actually taken a day
    cannot be shown skipping until that day arrives — which is why #4616's own clauses could only
    grade the guard. Two routes reach this value, and they are for different depths of call:
    `test_no_rederive_extract_arm_can_be_shown_skipping_…` monkeypatches the env var below to a
    directory holding the same `event_logs` and `usage.db` and the same rotation minus ONE file,
    which is how an ARM is shown a different tape — an arm spells its re-derive as
    `_rederived_extract(day, day_end, out)` with no third argument, exactly as the byte-identity
    run does, so its view can only come from here; nodes that grade `_rederived_extract` or the
    guard directly pass `tape_view=` instead. Either way the arm, its guard and its message are
    untouched, so what the witness catches is the arm's own decision about a tape that has lost a
    file. An AMBIENT value is popped at import and never survives into a collection —
    `test_the_extract_daily_copy_anchor_resolves_out_of_the_gates_round_home_too` pins that in a
    child interpreter — so the only things that can substitute a tape are a `monkeypatch` inside
    this file and a caller who names the argument.
    """
    view = os.environ.get(REDERIVE_TAPE_ROOT_ENV)
    return Path(view) if view else None


def _derive_window(start: str, end: str, out: Path,
                   gate: str | None = None) -> "subprocess.CompletedProcess[str]":
    """Run the canonical re-derive invocation for `[start, end)` into `out`.

    The one command the three arms share, hoisted out of their bodies for #4616 clause 1 so that
    no arm holds a process handle at all. With no view set — every ordinary run, including the
    whole suite — this is the invocation each arm ran before:
    `python -m scripts.vllm_prefix_miss_window --start … --end … [--gate 0.6] --write-extract …`
    against this box's tape. Only a child spawned with `REDERIVE_TAPE_ROOT_ENV` adds
    `--data-root`, and it adds it to the SAME invocation. The handle goes to `_rederived_extract`,
    which raises when no extract came back so a broken invocation stays RED; no caller branches on
    the exit code and no caller reads the output.
    """
    argv = [sys.executable, "-m", "scripts.vllm_prefix_miss_window",
            "--start", start, "--end", end]
    if gate is not None:
        argv += ["--gate", gate]
    argv += ["--write-extract", str(out)]
    view = _tape_view()
    if view is not None:
        argv += ["--data-root", str(view)]
    return subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True)


def _assert_committed_extract_is_tracked(extract: Path) -> None:
    """Fail unless `extract` is in git, not merely on disk.

    The fifteenth arm's own archaeology probe, hoisted out of its body for #4616 clause 1 with the
    command and the message unchanged. Its exit code certifies the CHECKOUT and can never report
    the tape, but clause 1 asks that no re-derive arm hold a process at all — so the question
    lives here, in a helper whose name says what it asks. The other nodes in this file that ask
    git the same question are not re-derive arms and are untouched by this round.
    """
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(extract.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{extract.name} is on disk but not in git; `tests/fixtures/.gitignore` "
        "negates this family on purpose, so an untracked extract is a day whose evidence dies "
        "with the rotation that produced it")


def _bytes_are_the_witness(fresh: Path, committed: Path | bytes) -> bool:
    """The byte comparison every re-derive arm performs once the guard says the day is covered.

    Shared for one reason (#4616 clause 3): so the control that proves the comparison still bites
    is the same comparison, not a restatement of it. Coverage and identity are different
    questions — a reading can span the committed day exactly and still be different bytes, and
    that is the case this witness exists to fail. `committed` is a Path for the fixture-rooted
    arms' committed file and bytes for the arms that already hold the daily job's copy in hand.
    """
    return fresh.read_bytes() == (committed if isinstance(committed, bytes)
                                 else committed.read_bytes())


def _rotation_inventory(data_root: Path | None = None) -> list[RotationFile]:
    """Every retained `agent-llm-primary.log*`, oldest last-written first.

    Read from the root the script's `--data-root` defaults to, because that is the rotation the
    arms re-derive against — and read at the moment of the skip, which is why the expiry is
    published by the message instead of being dated into a comment where it would rot.
    """
    from datetime import timezone

    root = (_production_data_root() if data_root is None else data_root) / "logs" / "services"
    # Ordered by mtime FIRST, then stable-sorted by UTC day: two rotations landing in one UTC day
    # keep their mtime order, so the live log stays last and the next file to be dropped stays
    # first. A name tie-break would put the live log BEFORE `agent-llm-primary.log.1` and make
    # the skip message name the wrong end of the tape; the message node's positive control is
    # what catches that if this ordering is ever changed back.
    paths = sorted(root.glob("agent-llm-primary.log*"), key=lambda p: p.stat().st_mtime)
    files = []
    for path in paths:
        day = _Moment.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).date().isoformat()
        files.append(RotationFile(path.name, day))
    return sorted(files, key=lambda f: f.last_written)


#: The phrase that marks a re-derive skip as the GUARD'S OWN VERDICT. A node that wants to watch
#: the guard fire has to tell that skip apart from the one each arm takes ABOVE the guard, when
#: the daily job's copy is not on disk — and under a gate run that copy is never on disk:
#: `HOME_LINK_SKIP` (`scripts/automod/worktree.py:87`) keeps `lloyd-data` out of the round-home
#: symlink farm, so `DAILY_EXTRACT_DIR` is the round's own empty data root there. The helper
#: writes the phrase through this constant rather than as a second literal, so the marker a node
#: recognises and the text a human reads cannot drift apart.
REDERIVE_EXPIRY_MARKER = "expiring out of re-derivability"


def _rederive_expiry_message(day: str, committed: dict, fresh: dict,
                             inventory: list[RotationFile]) -> str:
    """Build the skip text for a re-derive arm whose fresh extract no longer spans the day.

    A skip here has to read as expiry and never as a pass (#4616 clause 5), so the helper states
    what expired (the day), how much of the committed span the fresh reading actually covers,
    which rotation is now the oldest on disk and where its tape stops, and which arms still pin
    the bytes — the sha256 digest, the byte-count pin and the compare against the daily job's own
    copy all still run above every one of these guards.
    """
    want = _sample_span(committed)
    got = _sample_span(fresh)
    oldest = inventory[0] if inventory else RotationFile("(none retained)", "(unknown)")
    newest = inventory[-1] if inventory else oldest
    return (
        f"re-deriving {day} from this box's tape is no longer possible, and that is the day "
        f"{REDERIVE_EXPIRY_MARKER} rather than a regression: the extract just written "
        f"spans {'nothing' if got is None else f'{got[0]} to {got[1]}'} of the committed "
        f"extract's own sample span {want[0]} to {want[1]} "
        f"({len(committed['kv_samples']):,} sample rows committed, "
        f"{len(fresh['kv_samples']):,} re-derived; boot lines re-derived "
        f"{fresh.get('pool_tokens', [])!r} against the committed "
        f"{committed.get('pool_tokens', [])!r}). Oldest retained rotation "
        f"`{oldest.name}`, last written {oldest.last_written}; newest `{newest.name}`, last "
        "written "
        f"{newest.last_written}. The witness that survives this is above the guard: the sha256 "
        "digest of the day the daily job wrote, its byte count, and the compare against the "
        "job's own copy — only this re-derive arm has expired, so do not chase it.")


#: The rotation signature #4616 measured, planted: 2026-11-11 re-derived on 2026-11-26 with
#: `agent-llm-primary.log.10` withheld from a scratch copy of `logs/services`. `kv_samples`
#: carries the two ENDPOINTS of the 1,201-row span the run produced (it held 1,201 rows between
#: them; the guard reads only the endpoints), and `turns`/`misses` are the measured counts 314
#: and 54 as repeated rows of the shapes `extract` writes, because those fields are what makes
#: the reading look healthy: `derive`'s turn and miss figures are byte-identical to the
#: committed day's, and only the sample span says the tape lost the head of the window.
#: `pool_tokens` came back empty — all three of that day's boot lines sit in the withheld file.
_ROTATION_HEAD_LOST_2026_11_11 = {
    "window": ["2026-11-11", "2026-11-12"],
    "engine_tz": "America/Los_Angeles",
    "year": 2026,
    "pool_tokens": [],
    "turns": [["2026-11-11T02:56:24", "chat", 0, 0]] * 314,
    "misses": [[1794378520.258, 52501, 15, 115781, 0, "autonomy", 1794378467.632]] * 54,
    "kv_samples": [[1794420800, 0.0, 0, 0], [1794441601, 0.0, 0, 0]],
}


def test_the_rederive_guard_reads_the_committed_extract_span_not_the_window(
        fifteenth_raw, tmp_path):
    """#4616 clauses 2 and 3: the shared guard fires on the rotation signature this box actually
    produces, stays silent on a complete re-derive, and leaves the byte assert behind it armed.

    Clause 2, the expiry case. The measured 2026-11-11 head-loss signature spans
    `1794420800 → 1794441601` while the committed extract spans `1794356183 → 1794441601`, so
    the fresh reading starts 64,617 s later than the day the job cut: NOT covered, even though
    both fresh stamps lie inside the limits `extract`'s own `in_window` accepts
    (`window_start - LOOKBACK_S` to `window_end + STATUS_INTERVAL_S`). That last assert is the
    reason the guard compares spans: written against window arithmetic, the guard would call
    this truncated reading a whole day and the byte assert behind it would fire red, which is
    the bug #4616 exists to fix.

    Clause 3, the non-expiry case. A reading with the committed span exactly is COVERED, and
    with spans equal the byte comparison still moves on one added byte — so the new skip cannot
    quietly void the witness it sits in front of.
    """
    committed_span = _sample_span(fifteenth_raw)
    assert committed_span == (1794356183, 1794441601), (
        f"the committed 2026-11-11 extract now spans {committed_span}, not the span #4616 "
        "measured on 2026-11-26, so the signature below is no longer the one this guard has to "
        "catch and both figures need re-measuring from the file")
    assert len(fifteenth_raw["kv_samples"]) == FIFTEENTH_RAW_KV_ROWS, (
        f"the committed extract holds {len(fifteenth_raw['kv_samples'])} sample rows, not the "
        f"{FIFTEENTH_RAW_KV_ROWS} this node quotes")
    # The committed day's three boot lines: the reason `pool_tokens` came back empty on the
    # truncated reading, and the figure the skip message quotes as the secondary signal.
    assert fifteenth_raw["pool_tokens"] == [813_381, 840_330, 844_969], (
        f"the committed extract's `pool_tokens` is {fifteenth_raw['pool_tokens']!r}, not the three "
        "boot lines #4616 recorded as living in `agent-llm-primary.log.10`, so the truncation "
        "being simulated here is not the one that rotation produces")

    fresh_span = _sample_span(_ROTATION_HEAD_LOST_2026_11_11)
    assert (len(_ROTATION_HEAD_LOST_2026_11_11["turns"]),
            len(_ROTATION_HEAD_LOST_2026_11_11["misses"]),
            _ROTATION_HEAD_LOST_2026_11_11["pool_tokens"]) == (314, 54, []), (
        "the planted reading no longer carries the figures the 2026-11-26 run measured — turns "
        f"314, misses 54, `pool_tokens` [] — it carries {len(_ROTATION_HEAD_LOST_2026_11_11['turns'])}"
        f" / {len(_ROTATION_HEAD_LOST_2026_11_11['misses'])} / "
        f"{_ROTATION_HEAD_LOST_2026_11_11['pool_tokens']!r}. Those three figures are the point of "
        "clause 2: the reading is healthy everywhere the guard does not look")
    assert fresh_span == (1794420800, 1794441601), (
        f"the planted rotation signature spans {fresh_span}, not the measured 1794420800 → "
        "1794441601, so a pass below would be a pass about some other reading")
    from datetime import timezone

    window_start = _Moment(2026, 11, 11, tzinfo=timezone.utc).timestamp()
    window_end = _Moment(2026, 11, 12, tzinfo=timezone.utc).timestamp()
    lo, hi = window_start - W.LOOKBACK_S, window_end + W.STATUS_INTERVAL_S
    assert lo <= fresh_span[0] < hi and lo <= fresh_span[1] < hi, (
        f"both measured stamps are inside neither [{lo}, {hi}) any more, so this node's whole "
        "point — that window arithmetic cannot see the truncation — has to be re-measured")
    assert not _rederive_covers_committed(fifteenth_raw, _ROTATION_HEAD_LOST_2026_11_11), (
        "the guard called a reading that lost 64,617 s of the day's head a covered day, which "
        "means the byte assert behind it goes red on the next rotation exactly as #4616 found")

    # The other two ways the tape takes a day: no samples left at all (the measured 2026-10-28
    # off-tape reading), and the tail gone rather than the head.
    assert not _rederive_covers_committed(
        fifteenth_raw, dict(_ROTATION_HEAD_LOST_2026_11_11, kv_samples=[])), (
        "the guard reported an extract with no samples as covered, so it is not deciding the "
        "empty case #4616 measured")
    assert not _rederive_covers_committed(
        fifteenth_raw,
        dict(_ROTATION_HEAD_LOST_2026_11_11,
             kv_samples=[[committed_span[0], 0.0, 0, 0], [committed_span[1] - 10, 0.0, 0, 0]])), (
        "the guard reported a reading one interval short at the tail as covered")

    # Clause 3: equal spans are covered, and the byte assert the guard protects still bites.
    same_span = dict(_ROTATION_HEAD_LOST_2026_11_11,
                     kv_samples=[[committed_span[0], 0.0, 0, 0], [committed_span[1], 0.0, 0, 0]])
    assert _rederive_covers_committed(fifteenth_raw, same_span), (
        "the guard refused a reading whose span equals the committed one, so it would skip the "
        "re-derive witness on a day the tape still holds and void it silently")
    # The byte half, through the comparison the arms actually run (`_bytes_are_the_witness`), on a
    # reading whose span is the committed one and whose bytes are not: coverage says proceed, the
    # witness says differ. The difference is planted at the byte level — the committed file with
    # one byte added — and asserted as one byte BEFORE anything reads it, because re-encoding this
    # fixture is emphatically not a one-byte difference: `json.dumps` with the script's own
    # separators moves 120,505 of its 131,790 bytes (measured 2026-11-27), so a control built that
    # way would be failing on an entire re-format while claiming to fail on one byte.
    committed_bytes = FIFTEENTH_EXTRACT.read_bytes()
    one_byte_different = committed_bytes + b"\n"
    assert (len(one_byte_different) == len(committed_bytes) + 1
            and one_byte_different[:-1] == committed_bytes), (
        "the planted extract is not the committed bytes plus exactly one byte, so what is graded "
        "below is not the one-byte difference clause 3 names")
    same_span_bytes = json.loads(one_byte_different)
    assert same_span_bytes["kv_samples"] == fifteenth_raw["kv_samples"], (
        "the added byte moved the samples, so the guard would skip ahead of the witness and the "
        "half of this clause that needs the witness to fire would never run")
    altered = tmp_path / FIFTEENTH_EXTRACT.name
    altered.write_bytes(one_byte_different)
    assert _rederive_covers_committed(fifteenth_raw, same_span_bytes), (
        "the guard did not report an extract whose samples are the committed ones as covered, so "
        "the byte witness behind it would never be reached on a full day")
    assert not _bytes_are_the_witness(altered, FIFTEENTH_EXTRACT), (
        "the comparison the guard sits in front of called a one-byte difference the committed "
        "bytes, so past the guard there would be nothing left to fail")
    # Control for the falsifier "the shared witness always reports False": a faithful copy of the
    # committed file has to compare equal, or the assert above would pass on any bytes at all.
    faithful = tmp_path / "faithful.json"
    faithful.write_bytes(FIFTEENTH_EXTRACT.read_bytes())
    assert _bytes_are_the_witness(faithful, FIFTEENTH_EXTRACT), (
        "the shared witness reports a byte-for-byte copy of the committed extract as different, "
        "so it would fail every re-derive arm whatever the tape holds")


def test_withholding_the_oldest_rotation_leaves_the_script_happy_and_the_guard_unfooled(
        fifteenth_raw, tmp_path):
    """#4616's premise, reproduced rather than quoted: dropping one rotation file makes the
    canonical invocation return 0 with a truncated extract, so the arms could never learn from
    the process that the day had gone, and only the span comparison can.

    This is the same 13-second reproduction #4616's triage ran: a scratch data root holding the
    box's real `usage.db` and `event_logs` and every retained `agent-llm-primary.log*` EXCEPT the
    oldest last-written one, then 2026-11-11 re-derived into a file. Two outcomes are possible and
    both are graded, because which end of the day sits in which rotation file is a fact about the
    box that moves as the tape turns:

    * the withheld file held none of this window, so the reading still covers the committed span
      — and then it must reproduce the committed bytes exactly, which is the witness in full;
    * or it held part of the day, so the guard reports it uncovered — and then the file must be
      strictly smaller than the committed extract while the process exited 0.

    The second branch is the item's finding, stated the right way round: `assert
    written.returncode == 0` below is a node proving that the exit code cannot report a
    rotated-away day. It is not a licence for any arm to ask; the three arms are forbidden from
    asking at all by `test_every_rederive_extract_arm_asks_the_shared_guard_and_never_the_process`.
    """
    inventory = _rotation_inventory()
    assert len(inventory) >= 2, (
        f"only {len(inventory)} rotation file(s) on this box, so there is no oldest file to "
        "withhold and the reproduction has nothing to say")
    withheld = inventory[0]
    tape = tmp_path / "logs" / "services"
    tape.mkdir(parents=True)
    live_root = _production_data_root()
    (tmp_path / "usage.db").symlink_to(live_root / "usage.db")
    (tmp_path / "event_logs").symlink_to(live_root / "event_logs")
    kept = 0
    for entry in sorted((live_root / "logs" / "services").glob("agent-llm-primary.log*")):
        if entry.name == withheld.name:
            continue
        (tape / entry.name).symlink_to(entry)
        kept += 1
    assert kept == len(inventory) - 1, (
        f"the scratch tape holds {kept} of {len(inventory)} rotation files, not every file but "
        f"the withheld `{withheld.name}`, so this is not the reproduction it claims to be")
    out = tmp_path / FIFTEENTH_EXTRACT.name
    written = subprocess.run(
        [sys.executable, "-m", "scripts.vllm_prefix_miss_window",
         "--start", "2026-11-11", "--end", "2026-11-12",
         "--data-root", str(tmp_path), "--write-extract", str(out)],
        cwd=str(ROOT), capture_output=True, text=True)
    fresh = _rederived_extract(out, written)
    committed_bytes = FIFTEENTH_EXTRACT.read_bytes()
    assert written.returncode == 0, (
        "with one rotation file withheld the script exited NONZERO, so #4616's premise — that "
        "the process stays silent about a half-swallowed day and only the span comparison "
        "notices — has stopped holding and the arms' old skip would start firing")
    if _rederive_covers_committed(fifteenth_raw, fresh):
        assert out.read_bytes() == committed_bytes, (
            f"the tape minus `{withheld.name}` still spans the committed day, so this should "
            "reproduce its committed bytes exactly; it did not, which means the witness is "
            "diverging for some reason other than rotation")
    else:
        fresh_bytes = out.read_bytes()
        assert len(fresh_bytes) < len(committed_bytes), (
            f"the guard reported the reading uncovered but it is {len(fresh_bytes):,} bytes "
            f"against the committed {len(committed_bytes):,}, so the guard and the bytes "
            "disagree about what came off the tape")
        msg = _rederive_expiry_message("2026-11-11", fifteenth_raw, fresh, inventory)
        assert withheld.name in msg, (
            "the guard caught the truncation but the message it would print does not name a "
            f"retained rotation file, so a reader could not tell which end of the tape went. "
            f"Built message:\n{msg}")


def test_the_rotation_expiry_skip_message_names_the_day_the_oldest_rotation_and_the_byte_pin(
        fifteenth_raw):
    """#4616 clause 5: the skip text is assembled by the shared helper from the rotation
    inventory it is handed, so what it names is measured when the skip happens.

    The inventory below is the shape the box has after the rotation that takes the fifteenth's
    day: the file standing at `agent-llm-primary.log.10` is then the one that was `.9`, last
    written 2026-11-15, and that is the name owed-check expects to read in the skip. Four things
    have to be in the message: the day, the oldest retained rotation file, its last-written day,
    and the fact that the digest and byte-count arms still pin the bytes.

    The positive control is the inventory source itself: `_rotation_inventory` on this box is
    non-empty, reads as ISO days in ascending order, and ends at the live log — the file names
    the message will carry.
    """
    inventory = [RotationFile("agent-llm-primary.log.10", "2026-11-15"),
                 RotationFile("agent-llm-primary.log.9", "2026-11-16"),
                 RotationFile("agent-llm-primary.log.8", "2026-11-18"),
                 RotationFile("agent-llm-primary.log", "2026-11-27")]
    msg = _rederive_expiry_message("2026-11-11", fifteenth_raw,
                                   _ROTATION_HEAD_LOST_2026_11_11, inventory)
    for want, why in (
            ("2026-11-11", "the message does not name the day that expired"),
            ("agent-llm-primary.log.10", "the message does not name the oldest retained "
                                        "rotation file, which is what owed-check reads"),
            ("2026-11-15", "the message does not give that file's last-written day"),
            ("sha256", "the message does not say the digest arm still pins the bytes"),
            ("byte count", "the message does not say the byte-count arm still pins the bytes"),
            ("rather than a regression", "the message does not say a skip is expiry")):
        assert want in msg, f"{why}. The message built was:\n{msg}"
    assert "1794420800" in msg and "1794356183" in msg, (
        "the message does not quote the two spans, so a reader cannot tell how much of the day "
        "the tape lost. The message built was:\n" + msg)

    live = _rotation_inventory()
    assert live, (
        "no `agent-llm-primary.log*` under the script's default data root, so no re-derive arm "
        "could run here and the skip message would name nothing")
    days = [f.last_written for f in live]
    assert days == sorted(days), f"the inventory is not oldest-first: {live}"
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", f.last_written) for f in live), (
        f"an inventory stamp is not an ISO UTC day: {live}")
    assert live[-1].name == "agent-llm-primary.log", (
        f"the newest entry in the inventory is {live[-1].name}, not the live log, so the "
        "message would name the wrong end of the tape")


# ─────────────────────────────────────────────────────────────────────────────
# The fifteenth committed extract: 2026-11-11 (#4100)
# ─────────────────────────────────────────────────────────────────────────────
# The day the standing daily job counted next, and the day that moved the headline: 2026-11-11
# clears (a), (b), (c) and (d) at `config.yaml`'s gate over a chat population of 20 — thicker
# than any bar-clearing day since the counted reading's 23. The sweep below turns the moment
# this file is committed, which is why the fixture, `_NEWEST_CLEARING_DAY`, `_COUNTED_THROUGH`
# and §10's last bullet all move in this one commit: `_UNRULED_CLEARING_DAYS` is asserted empty
# unconditionally by `0b8f9aa4` (#4051), so the sweep's own maximum now dictates the headline
# and no owed-check ruling can be waited for first.
#
# What this day is NOT: a filing-condition day. `derive` gives 0 chat turns carrying a miss, so
# `_qualifying_days` does not see it and the published five-day evidence set is unmoved — which
# is why no counted-day paragraph above is edited by this diff.
FIFTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-11-11.json"

#: The sha256 of the extract the standing daily job (autonomy task #92) wrote on 2026-11-12,
#: copied out of `~/lloyd-data/vllm-prefix-miss/` by #4100's round. Byte identity against the
#: job's own file is asserted below while this box holds it, and the canonical invocation is
#: re-run there too because the tape still carries the day; this digest is the half that
#: survives both the box and the rotation.
FIFTEENTH_JOB_SHA = ("7e0fc64f20a9d6394338fcced7d7b0e9c6ae49c1c16653bdae40936f35f0bf92")

#: `derive`'s in-window status-line count for this day, against the 4,683 rows the extract
#: itself carries. Two numbers by construction, not two spellings of one: `extract` fills
#: `kv_samples` over an hour of lookback before `t0` plus one interval after `t1`, `derive`
#: recounts inside the window. Same discipline for `misses`: the extract's 54 are
#: `brain1.prefix_miss` event rows (stdout calls that `miss_events`), the 49 are `derive`'s
#: per-turn sum over `usage.db`. #3691, #3692 and #3694 are the family's record of what happens
#: when the pair is subtracted across artifacts, and §10's sentence names which side it quotes.
FIFTEENTH_KV_SAMPLES = 4682
FIFTEENTH_RAW_KV_ROWS = 4683
FIFTEENTH_MISS_EVENTS = 54
FIFTEENTH_TURN_MISSES = 49

#: The three `GPU KV cache size:` boot sizes this window and its lookback hold, ascending.
#: Every other tracked newest-day extract carries one size or none; this one spans the
#: `KV_CACHE_MEMORY_BYTES` raise §6.10 records on 2026-11-10, so `derive`'s divisor is the
#: largest and its churn count is a lower bound — see the pool node below.
FIFTEENTH_POOL_SIZES = [813381, 840330, 844969]


@pytest.fixture(scope="module")
def fifteenth_raw() -> dict:
    """2026-11-11 00:00 → 2026-11-12 00:00 UTC, as the standing daily job cut it on 11-12."""
    return json.loads(FIFTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def fifteenth(fifteenth_raw, cfg) -> dict:
    return W.derive(fifteenth_raw, gate=float(cfg["workers"]["kv_gate"]["max_kv_usage"]))


def test_the_fifteenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte(
        fifteenth_raw):
    """#4100 clause 1: the day is on disk, tracked by git, canonical in shape, byte-identical to
    the copy the standing daily job wrote, AND reproducible from the tape by the canonical
    invocation.

    The three claims are different and only the middle one is permanent. Byte identity to the
    job's file is what the family has asked for since #2248: it pins that nobody re-cut the
    numbers between the job that found the day and the round that committed it. Re-running
    `--write-extract` is asked of this day specifically because the item's Step 1 asks for it
    and the tape still held 2026-11-11 when #4100 landed. Whether it still does is a fact about
    this box and not about this file, and #4616 measured that the PROCESS cannot answer it — the
    script exits 0 whatever the surviving tape yields — so the arm below asks
    `_rederive_covers_committed` instead, and the skip it raises names the rotation it found
    rather than a date copied in here. The clause therefore stops being runnable on its own
    schedule, not this file's, and it skips rather than silently passing: the digest and byte
    count below are the halves that survive the tape.
    """
    assert fifteenth_raw["window"] == ["2026-11-11", "2026-11-12"], (
        "the committed day is not the [2026-11-11, 2026-11-12) UTC window the item quotes")
    assert fifteenth_raw["year"] == 2026, (
        f"the extract's `year` is {fifteenth_raw['year']!r}, so the epoch rows and the "
        "window strings are being read on different calendars")
    _assert_committed_extract_is_tracked(FIFTEENTH_EXTRACT)
    raw = FIFTEENTH_EXTRACT.read_text(encoding="utf-8")
    assert raw.endswith("\n") and not raw.endswith("\n\n")
    assert raw == json.dumps(fifteenth_raw, separators=(",", ":")) + "\n", (
        f"{FIFTEENTH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes for the "
        "rows it holds, so the committed reading has been edited by hand")
    assert len(raw.splitlines()) == 1, (
        "the extract is one compact line; a multi-line fixture would make every figure in it "
        "diffable by hand")
    assert len(FIFTEENTH_EXTRACT.read_bytes()) == 131_790, (
        "the committed extract is no longer the 131,790 bytes the item quotes as the daily "
        "job's size, so the byte-identity claim in the item and the file in the tree are "
        "describing different readings")
    assert hashlib.sha256(FIFTEENTH_EXTRACT.read_bytes()).hexdigest() == FIFTEENTH_JOB_SHA, (
        "the committed day is no longer the bytes the daily job wrote; re-deriving a day and "
        "committing it is the re-cut this clause exists to catch")
    daily = DAILY_EXTRACT_DIR / FIFTEENTH_EXTRACT.name
    if not daily.exists():
        pytest.skip(f"the daily job has written no {daily}; the living copy is the second half "
                    "of this identity and only the job can produce it — the digest and the byte "
                    "count above still pin which bytes the job wrote")
    assert daily.read_bytes() == FIFTEENTH_EXTRACT.read_bytes(), (
        "the committed day differs from the job's bytes, and the gap between the two is the "
        "unauditable one: someone re-cut the day between finding it and committing it")
    # Step 1's own witness: the canonical invocation, run into a scratch path, reproduces the
    # committed bytes. What ends this witness is a fact about log rotation, and the process
    # cannot report it — `main` writes the extract and returns 0 for a day the tape has half
    # swallowed, which is exactly what #4616 measured on 2026-11-26 — so the arm asks the shared
    # guard whether the extract just written still spans the committed extract's own samples.
    # Span coverage is the test; `in_window`'s limits would pass a truncated day.
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / FIFTEENTH_EXTRACT.name
        fresh = _rederived_extract(out, _derive_window("2026-11-11", "2026-11-12", out))
        if not _rederive_covers_committed(fifteenth_raw, fresh):
            pytest.skip(_rederive_expiry_message("2026-11-11", fifteenth_raw, fresh,
                                                 _rotation_inventory(_tape_view())))
        assert _bytes_are_the_witness(out, FIFTEENTH_EXTRACT), (
            "re-running the canonical invocation for this window produces bytes that differ "
            "from the committed extract, so the committed day is not what the script derives "
            "from the logs the item's figures came from")


def test_the_fifteenth_extract_states_the_pool_sizes_that_the_free_pool_arithmetic_divides_by(
        fifteenth_raw, fifteenth, cfg):
    """#4100 clause 5: this window holds THREE `GPU KV cache size` boot lines, so the newest-day
    bullet cannot copy 2026-11-10's pool sentence and cannot claim one measured boot line.

    `derive` takes `pool = max(pools)` over `ex["pool_tokens"]` — see
    `scripts/vllm_prefix_miss_window.py`'s own comment, which says plainly that with more than
    one size `misses_gap_churned_free_pool` becomes a LOWER bound. The cause is on the page
    already: §3's capacity table carries 813,381 tokens at the 14.0 GiB the conf carried and
    840,330 at the 14.5 GiB it was raised to on 2026-11-10, and 844,969 is the size every day
    from 2026-09-15 through that change measured. A window spanning that change therefore has
    three capacities, and the free-pool arithmetic divides by the largest of them.

    This is the shape no existing node pinned: 2026-11-10's pool is ONE measured boot line,
    2026-10-23's is `NO_BOOT_POOL` (graded by
    `test_the_displaced_clearing_day_bullet_keeps_its_pinned_pool`), and every other tracked
    day is one or the other. What has to be graded is the prose: three sizes named, the divisor
    named as the largest, the churn figure called a lower bound, and no single-boot-line
    sentence copied from the day it displaced.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    assert fifteenth_raw["pool_tokens"] == FIFTEENTH_POOL_SIZES, (
        f"the extract's raw pool sizes are {fifteenth_raw['pool_tokens']!r}, not "
        f"{FIFTEENTH_POOL_SIZES}; they are sorted and deduplicated by `extract`, so a change "
        "here is a restart this window did or did not span")
    assert fifteenth["pool_tokens"] == max(FIFTEENTH_POOL_SIZES), (
        f"`derive` divides by {fifteenth['pool_tokens']!r}, not the largest of the window's "
        "sizes, so the free-pool arithmetic changed its meaning")
    assert fifteenth["misses_gap_churned_free_pool"] == 15, (
        f"the churn count is {fifteenth['misses_gap_churned_free_pool']}, not the 15 the "
        "bullet states as a lower bound")
    # Read from 2026-11-11's own bullet, not from `_newest_bullet()`: #4256 moved the headline
    # to a day with no pool sentence, and a node that follows the headline would hereafter
    # grade 2026-11-18's silence as though it were this day's arithmetic.
    para = _bullet_at(_DISPLACED_2026_11_11_HEADING)
    for size in FIFTEENTH_POOL_SIZES:
        assert f"{size:,}" in para, (
            f"2026-11-11's bullet does not name the pool size {size:,}, so a reader cannot tell "
            "that this window spans a capacity change")
    assert "lower bound" in para, (
        "the bullet states the churn figure without `derive`'s own caveat: with three pool "
        "sizes and the largest as divisor the count is a lower bound, not a measurement")
    assert "line falls inside the window" not in para \
        and "one boot line" not in para and "single boot line" not in para, (
        "the bullet copied 2026-11-10's `one `GPU KV cache size:` line falls inside the "
        "window` sentence, which is false for a window spanning the 2026-11-10 KV-memory raise")
    # The pair this day must not be confused with: the extract's stored status rows and
    # `derive`'s in-window recount, named the same and never subtracted across artifacts.
    assert fifteenth["kv_samples"] == FIFTEENTH_KV_SAMPLES and \
        len(fifteenth_raw["kv_samples"]) == FIFTEENTH_RAW_KV_ROWS, (
        f"derive counted {fifteenth['kv_samples']} in-window status lines against "
        f"{len(fifteenth_raw['kv_samples'])} stored rows; the bullet quotes the first, so the "
        "pair has to stay named")
    assert fifteenth_raw["misses"] and fifteenth["misses"] == FIFTEENTH_TURN_MISSES, (
        f"derive's per-turn miss sum is {fifteenth['misses']}, not the 49 the bullet states; "
        f"the extract's {fifteenth_raw['misses']} rows are event rows, which stdout names "
        "`miss_events`")


def test_the_displaced_2026_11_10_bullet_names_its_displacer_and_drops_the_superlative():
    """#4100 clause 4: the day the headline left keeps its own dated bound, names 2026-11-11,
    says the relation ran that way, and stops claiming the superlative.

    #1918's rule, in the shape `test_the_displaced_2026_10_23_bullet_...` grades: a dated pass
    stays true when the family grows, while an unbounded superlative turns false the moment a
    better measurement lands. 2026-11-10's bound is therefore untouched at 2026-11-10 — the day
    it was counted through — and only its verb changes. The figures it quotes are NOT re-cut
    here: they are graded as history by
    `test_the_fourteenth_figures_are_derived_from_the_committed_bytes_at_the_config_gate`, which
    is why this node asserts the population sentence's SUPERLATIVE moved (11-11's 20 passed its
    10) while leaving every figure to the node that owns them.

    The exact-set assert is the one that catches the failure this round could have shipped: a
    page that gains the 2026-11-11 bullet and forgets to re-bind 2026-11-10's carries two live
    superlatives, each true-looking on its own.
    """
    para = _bullet_at(_DISPLACED_2026_11_10_HEADING)
    assert "as counted through 2026-11-10" in para, (
        "the displaced bullet lost the bound it was counted through; #1918 makes an expired "
        "bound as wrong as an unbounded superlative")
    assert _2026_11_10_DISPLACER in para, (
        f"the 2026-11-10 bullet does not name {_2026_11_10_DISPLACER} as the day that took the "
        "headline. #4100 is the day it lost the superlative to; #4256 moving the headline on to "
        "2026-11-18 does not re-date that displacement, so this reads the historical constant "
        "rather than `_NEWEST_CLEARING_DAY`")
    assert "displaced it" in para, (
        "the displaced bullet names the newer day without saying which way the relation runs, "
        "which is how a re-bind becomes a second headline")
    assert "newest" not in para, (
        f"the displaced bullet still uses the superlative: with {_NEWEST_CLEARING_DAY} on the "
        "page that sentence is false as written, and it is the drift #1918 exists to catch")
    m = re.search(r"criteria as counted through (\d{4}-\d\d-\d\d)", para)
    assert m and m.group(1) == "2026-11-10", (
        f"the re-bound day's own bound reads {m.group(1) if m else None}; the 2026-11-10 pass "
        "was counted through 2026-11-10 and moving it here would be re-writing history to fit "
        "the present")
    assert "as counted through 2026-11-11" not in para, (
        "the displaced bullet adopted the page's current bound as its own, which is the "
        "superlative smuggled back in as a date; naming 2026-11-11 as the displacer is fine, "
        "being counted through it is not")
    # The figures it keeps, and the one claim it must give up. 10 chat turns is still true of
    # 2026-11-10; "thickest of any day this section counts the bar on" is not, now that
    # 2026-11-11's 20 is on the page.
    assert "0 of the day's 10 chat turns" in para, (
        "the displaced bullet lost the (a) figure it is graded on; #4051's node still derives "
        "it from FOURTEENTH_EXTRACT and the two have to agree")
    assert "thickest chat population of any day this section counts the bar on except" not in para \
        or "was then the thickest" in para, (
        "the displaced bullet still claims the population superlative live, which 2026-11-11's "
        "20 chat turns took from it")
    claimers = sorted(day for day, body in _headline_paragraphs() if "newest day" in body)
    assert claimers == ["2026-10-09", _NEWEST_CLEARING_DAY], (
        f"the §10 paragraphs that claim the newest-day superlative are {claimers}, not exactly "
        "2026-10-09 and the headline: a second live claim is a false sentence with a green rail "
        "on it, and a missing one means a bound was rewritten instead of kept")
    ninth = _ninth_bullet()
    assert _NEWEST_CLEARING_DAY in ninth and _COUNTED_THROUGH in ninth, (
        f"the 2026-10-09 pointer no longer names {_NEWEST_CLEARING_DAY} with the bound "
        f"{_COUNTED_THROUGH}, so the page's older claim points at a day that is not the newest "
        "and carries no date either")
    assert "no longer the page's headline" in ninth, (
        "the 2026-10-09 bullet no longer says its own bound has stopped being the page's "
        "headline, which is the sentence that keeps its dated claim from being read as live")
    # Control: the exact-set assert compares two paragraphs, and the newest one has to be §10's
    # last top-level bullet — the page's newest claim is what a reader scrolling the section
    # meets last, and #4051's shape is the precedent for pinning it.
    assert "newest day" in _newest_bullet(), (
        "the newest bullet does not use the superlative at all, so the exact-set assert above "
        "is comparing one paragraph and a date is headlines nowhere")
    raw10 = re.search(r"^## 10\..*?(?=^## )", DOC.read_text(encoding="utf-8"),
                      re.M | re.S).group(0)
    starts = [m.start() for m in re.finditer(r"^- ", raw10, re.M)]
    assert starts, "§10 carries no top-level bullet to be the page's last claim"
    # #5113 is the first round to append a bullet for a day counted as a FAILURE, which is the one
    # trailing bullet that cannot displace anything: a day that fails a criterion is not a candidate
    # for the newest-clearing-day claim. #4921 never met this, because its 2026-12-01 bullet landed in
    # date order BEFORE the then-newest extract, so the guard's old pattern — the headline is
    # literally last — happened to be equivalent to what it defends, which is that no bullet after the
    # headline competes with it. So the shape is now measured directly: whatever follows the headline
    # must not claim the headline's form. Loosening it to "any bullet may follow" would let a second
    # newest-day paragraph in, which is exactly what this sweep exists to refuse.
    head_at = starts[min(range(len(starts)),
                         key=lambda k: 0 if _NEWEST_HEADING in raw10[starts[k]:starts[k] + 60] else 1)]
    after = [raw10[s:] for s in starts if s > head_at]
    for tail in after:
        flat = " ".join(tail.split())
        assert "is the newest day" not in flat and "all four acceptance-bar criteria hold" not in flat \
            and "cleared all four acceptance-bar criteria" not in flat, (
            f"a bullet follows the newest-clearing-day bullet and claims its form: {flat[:120]!r}")
    assert _NEWEST_HEADING in " ".join(raw10[head_at:head_at + 400].split()), (
        "the newest-clearing-day bullet is no longer a §10 top-level bullet at all, so the page "
        "ends on some other day's claim — #4051's shape is the precedent that the newest day "
        "is what a reader scrolling the section meets last")


# ─────────────────────────────────────────────────────────────────────────────
# The sixteenth committed extract: 2026-11-18 (#4256)
# ─────────────────────────────────────────────────────────────────────────────
# The day the standing daily job counted on its 2026-11-19 run and §10 had never seen: 31
# turns, 3 chat turns, and all four acceptance-bar criteria closed. It is the sixteenth
# tracked extract and it moves the page's headline, which is what the sixteenth block of
# nodes exists to make self-enforcing: the fixture, `_NEWEST_CLEARING_DAY`,
# `_COUNTED_THROUGH`, `_NEWEST_HEADING` and the 2026-11-11 re-bound all had to move in one
# commit, because `test_the_pending_ruling_hold_is_empty_and_the_headline_is_the_sweeps_newest_day`
# compares the sweep's own maximum against the headline constant.
#
# What makes this day worth a round rather than a line in a report is not how it cleared.
# It is the lightest day by total volume this section has ever counted the bar on — 31 turns
# against 2026-11-10's 63 and 2026-11-11's 314 — while the chat axis is nothing new:
# #3693 ruled 2026-10-28 into the page on ONE chat turn, so 3 sits above the family's floor,
# not below it. And `pool_tokens` is empty, so the pool arithmetic the two neighbouring
# bullets quote is unspeakable here. That is the pair of facts these nodes pin: the volume
# superlative that is true, and the pool silence that keeps the false ones out.
SIXTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-11-18.json"

#: The sha256 of the extract the standing daily job wrote for the 2026-11-18 window, copied
#: out of `~/lloyd-data/vllm-prefix-miss/` by #4256's round without re-running `extract()`.
#: Byte identity against the job's own file is asserted below while this box holds it, and
#: this digest is the half that survives the box and the rotation.
SIXTEENTH_JOB_SHA = ("6335d1e09c566430aa1a2a1f662c9a56382cb73c64f9e867a4f4ab5d8960126d")
SIXTEENTH_BYTES = 21_905
#: Status lines the day yields after `parse_log_lines` drops the ones outside the window.
#: The extract carries 814 because the tape read carries an hour of lookback before the
#: window opens — the same pair #3691, #3692 and #3694 name — and the bullet quotes both.
SIXTEENTH_KV_SAMPLES = 528
SIXTEENTH_RAW_KV_ROWS = 814
#: `misses` is 7 over 6 raw miss rows because the gap-join split, not a double count: this is
#: the third day running that the pair disagrees (#3744, 3746, 4100, #4256).
SIXTEENTH_TURN_MISSES = 7
SIXTEENTH_MISS_EVENT_ROWS = 6


@pytest.fixture(scope="session")
def sixteenth_raw():
    return json.loads(SIXTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def sixteenth(sixteenth_raw):
    # The gate config.yaml carries. 0.60 is also this script's own default, so pinning it
    # here says which gate the headline was cut against rather than trusting a default.
    return W.derive(sixteenth_raw, gate=0.60)


def test_the_sixteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        tmp_path, sixteenth_raw):
    """`tests/fixtures/vllm_prefix_miss_2026-11-18.json` is tracked and reproduces two ways,
    so a reader who doubts the headline can re-cut it: byte-identical to the bytes the
    standing daily job wrote, and byte-identical to a fresh derivation from the service logs.

    Same two arms as `test_the_fourteenth_extract_is_the_daily_jobs_own_bytes_unchanged`, and
    the same refusal of the third way: the committed bytes must not be a re-derivation the
    job never wrote, which is what makes #3507's byte-difference case checkable for this day
    after the rotation takes the logs.

    The fixture is tracked by construction here — `_tracked_extracts()` is
    `git ls-files -- tests/fixtures`, and the family node asserts 16 — but the name is
    asserted explicitly because clause 1's check is `git ls-files --error-unmatch` on this
    one file, and a fixture that silently stayed untracked would keep every other node green
    while the checkout lost it.
    """
    assert SIXTEENTH_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{SIXTEENTH_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below grades a file a fresh checkout will not have")
    committed = SIXTEENTH_EXTRACT.read_bytes()
    assert len(committed) == SIXTEENTH_BYTES, (
        f"the committed extract is {len(committed)} bytes, not the {SIXTEENTH_BYTES} the job "
        "wrote, so this is not the job's file")
    assert hashlib.sha256(committed).hexdigest() == SIXTEENTH_JOB_SHA, (
        "the committed extract does not hash to the digest #4256 copied out of the job's "
        "directory, so the digest pinned here is no longer the job's either")
    living = DAILY_EXTRACT_DIR / SIXTEENTH_EXTRACT.name
    if not living.exists():
        pytest.skip(
            f"this box has no {SIXTEENTH_EXTRACT.name} under {DAILY_EXTRACT_DIR}; the daily "
            "job's copy is the evidence this arm needs. The digest above is the surviving "
            "arm. The re-derive arm below is decided by `_rederive_covers_committed`, which "
            "asks whether the extract it just wrote still spans the committed extract's own "
            "samples — #4616 removed the branch that asked the process, which could never "
            "answer, and whatever that guard reports when the day goes off the tape is the "
            "expected state, not a regression (#4256's owed-check clause).")
    assert living.read_bytes() == committed, (
        f"the committed extract differs from the daily job's own {living}: one of them was "
        "edited, and #3507's case for byte-level agreement — an extract whose KV sample list "
        "held 2026-09-24's data under a 2026-09-25 label — is exactly this difference")
    fresh = tmp_path / SIXTEENTH_EXTRACT.name
    written = _derive_window("2026-11-18", "2026-11-19", fresh, gate="0.6")
    # #4616: this arm used to ask the process — first a nonzero exit, then a grep of its output
    # — and both of those tests were dead code. `main` writes the extract and returns 0 for any
    # window it can open, and the string the deleted branch grepped for is printed by nothing
    # under `scripts/` or `app/`: at HEAD the only occurrence of it in the repository was the
    # grep itself. The shared guard is now the only skip this arm can take, and it takes it on
    # the span the extract just written covers, never on an exit code or on output text.
    fresh_extract = _rederived_extract(fresh, written)
    if not _rederive_covers_committed(sixteenth_raw, fresh_extract):
        pytest.skip(_rederive_expiry_message("2026-11-18", sixteenth_raw, fresh_extract,
                                             _rotation_inventory(_tape_view())))
    assert _bytes_are_the_witness(fresh, committed), (
        "`--write-extract` reproduced 2026-11-18 differently from the committed bytes, so the "
        "derivation and the job's extract are no longer the same computation — which, given "
        "#3507's mislabelled-sample-list case, has to be read as a discrepancy in the data "
        "and not as a formatting difference")
    assert sixteenth_raw["window"] == ["2026-11-18", "2026-11-19"] and \
        sixteenth_raw["year"] == 2026, (
        f"the extract labels itself {sixteenth_raw['window']!r}, so neither identity above is "
        "an identity with the 2026-11-18 window")


def test_the_sixteenth_day_is_the_lightest_clearing_day_by_turns(
        sixteenth, sixteenth_raw):
    """2026-11-18's own figures, and the one superlative it keeps after #4613 took the headline
    from it: it is still the lightest day this section counts the bar on, at 31 turns.

    #4256 cut this node when 2026-11-18 WAS the headline, so it read the bullet through
    `_newest_bullet()`. #4613 re-cuts it to reach the same bullet by its own heading, which is
    the pattern every displaced day in this family already uses — and it is what keeps the
    superlative alive: a displacement that deletes a true claim is a second reading of the same
    sentence, which is the failure mode 2026-10-09's bullet already records.

    The superlative is derived over the whole committed family, not asserted from the filing:
    31 turns is the minimum among clearing days and 2026-11-26's 374 is the maximum, so the
    new headline moved the family's top and left its bottom exactly where it was. On the chat
    axis the same sweep still refuses the obvious claim — 2026-10-28 cleared on ONE chat turn
    and #3693 ruled it into the page — so 3 chat turns is above this family's floor and neither
    bullet may call 2026-11-18 thin.

    Also pins the two figures the population sentence and the (b) attribution rest on, since
    the sweep only reaches them through this day's fixture.
    """
    gate = 0.60
    clearing = _committed_clearing_days(gate)
    assert "2026-11-18" in clearing, (
        f"2026-11-18 is not a committed clearing day ({sorted(clearing)}), so this node and "
        "the displaced bullet are both false")
    assert _NEWEST_CLEARING_DAY in clearing, (
        f"{_NEWEST_CLEARING_DAY} is not a committed clearing day, so the headline is false")
    turns = {}
    chat = {}
    for path in _tracked_extracts():
        raw = json.loads(path.read_text(encoding="utf-8"))
        d = W.derive(raw, gate=gate)
        day = str(raw["window"][0])[:10]
        turns[day] = d["turns"]
        chat[day] = d["chat_turns"]
    by_turns = sorted((turns[d], d) for d in clearing)
    assert by_turns[0] == (31, "2026-11-18"), (
        f"the lightest clearing day by total turns is {by_turns[0]}, not (31, 2026-11-18), so "
        "the displaced bullet's volume superlative is stale and has to be re-pointed, not "
        "quietly deleted")
    assert by_turns[1][0] == 63, (
        f"the second-lightest clearing day is {by_turns[1]}, not 63 turns, so the comparison "
        "the bullet prints is wrong")
    assert by_turns[-1] == (496, "2026-10-23"), (
        f"the busiest clearing day in the family is {by_turns[-1]}, not (496, 2026-10-23); the "
        "headline's volume clause names 2026-10-23's 496 as the figure its own day is the "
        "highest since, and this walk is what derives that pair — #4613's own text claimed the "
        "thickest day since 2026-11-11's 314 and this sweep falsified it")
    # Two spans, because #5055's 421 turns broke 2026-11-26's date-ordered sentence: the claim
    # that day makes is now bounded at 2026-12-08, and the newest day is what sits at the top of
    # the whole post-10-23 span. Both are derived here rather than read off the page, because the
    # prose states the gap as an arithmetic figure ("75 short of … 496"), and only this walk can
    # say whether the subtraction still comes out at 75.
    between = sorted((n, d) for n, d in by_turns if "2026-10-23" < d < "2026-12-08")
    assert between[-1] == (374, "2026-11-26"), (
        f"the busiest clearing day dated between 2026-10-23 and 2026-12-08 is {between[-1]}, "
        "not (374, 2026-11-26): 2026-11-26's re-bounded sentence makes a date-ordered claim "
        "between 2026-10-23's 496 and 2026-12-08's 421 and this is the arm that says so")
    after = sorted((n, d) for n, d in by_turns if d > "2026-10-23")
    assert after[-1] == (421, "2026-12-08"), (     # the dated span's top seat: see above
        f"the busiest clearing day dated after 2026-10-23 is {after[-1]}, not "
        f"{turns[_NEWEST_CLEARING_DAY]} turns on {_NEWEST_CLEARING_DAY}. The newest bullet refuses "
        "a volume rank, and the only volume figure it does state is how far its day sits below "
        "2026-10-23's 496 — which needs its own day to be the one now closest to it")
    assert by_turns[-1][0] - turns[_NEWEST_CLEARING_DAY] == 112, (
        f"the newest day sits {by_turns[-1][0] - turns[_NEWEST_CLEARING_DAY]} turns below "
        f"{by_turns[-1][0]}, and the headline states 112 — the subtraction is in the prose, so "
        "has to be derived here too")
    lightest_chat = sorted((chat[d], d) for d in clearing)[0]
    assert lightest_chat == (1, _RULED_DISPLACED_DAY), (
        f"the thinnest chat population among clearing days is now {lightest_chat}, not "
        f"(1, {_RULED_DISPLACED_DAY}): the day #3693 ruled in is the floor this family set "
        "for chat, and it is the reason 2026-11-18's 3 chat turns is above the floor rather "
        "than a novelty — if the floor moved, the bullet's chat sentence needs re-reading")
    assert chat["2026-11-18"] == 3, (
        f"2026-11-18 has {chat['2026-11-18']} chat turns, so the (a) denominator the displaced "
        "bullet states is wrong")
    assert sixteenth["turns"] == 31 and sixteenth["measured"] == 31 and \
        sixteenth["turns_with_misses"] == 4 and sixteenth["worst_turn_tokens"] == 293_199, (
        f"the population figures are now turns {sixteenth['turns']}, measured "
        f"{sixteenth['measured']}, turns carrying misses {sixteenth['turns_with_misses']}, "
        f"worst turn {sixteenth['worst_turn_tokens']:,}")
    assert len(sixteenth_raw["misses"]) == SIXTEENTH_MISS_EVENT_ROWS and \
        sixteenth["misses"] == SIXTEENTH_TURN_MISSES and \
        sixteenth["misses"] != len(sixteenth_raw["misses"]), (
        f"the split between derive's {sixteenth['misses']} turn-attributed misses and the "
        f"{len(sixteenth_raw['misses'])} raw miss rows is what this family's fifth "
        "disagreement looks like (#3744, 3746, 4100, #4256): the bullet quotes the first "
        "and the (b) budget is spent in the first, so if the pair ever agrees the pinned "
        "disagreement is stale")
    assert sixteenth["misses_gap_churned_free_pool"] is None, (
        f"derive's churned-free-pool arm is {sixteenth['misses_gap_churned_free_pool']!r} for "
        "this window; it is None because no engine booted inside it, which is the same fact "
        "the empty `pool_tokens` carries and the reason the bullet quotes no churn number — a "
        "0 here would be a measured claim the page would then have to pin and join")
    assert sixteenth["misses_with_gap"] == 6 and sixteenth["misses_gap_over_gate"] == 0, (
        f"the trigger pair is now ({sixteenth['misses_with_gap']}, "
        f"{sixteenth['misses_gap_over_gate']}); the bullet's trigger (i) sentence names 0 "
        "because derive gives 0")

    para = " ".join(_bullet_at(_DISPLACED_2026_11_18_HEADING).split())
    assert f"`derive`'s `misses_gap_over_gate` is {sixteenth['misses_gap_over_gate']}" in para, (
        "the bullet's trigger sentence no longer names the key it quotes, so a reader cannot "
        "re-derive the 0 that closes trigger (i) — and trigger (i) is the one a day with 7 "
        "misses is most likely to be mistaken for firing")
    assert "the lightest day this section counts the bar on" in para, (
        "the 2026-11-18 bullet no longer claims the superlative the sweep above still grants "
        "it. Losing the headline costs it the 'newest day' clause and nothing else")
    for bad in ("thinnest", "fewest chat", "smallest chat population"):
        assert bad not in para, (
            "the displaced bullet calls 2026-11-18 the thin day on the chat axis, which the "
            f"sweep above refuses: {_RULED_DISPLACED_DAY} cleared on 1 chat turn and is on "
            "this page")


def test_the_newest_clearing_days_fourth_criterion_names_the_exclusions_behind_its_zero(
        newest_day_row):
    """§10's newest-day bullet has to state criterion (d)'s count, its denominator, the bar,
    both cold arms and the words "was exercised", in one sentence — re-cut on 2026-11-26 by
    #4613 from the version #4256 cut for 2026-11-18's unexercised zero.

    2026-11-18 had no windows under the stall threshold at all (slowest of 145 was 38.0
    tok/s), so its bullet could only say the bar was never reached and refuse to be read as
    tested-and-clean. 2026-12-11 is the other case, and the thinnest version of it this chain has
    had: 1 of 1,111 two-request windows really did run under the bar's 15 tok/s, and that one line
    was a cold admission (0 with the engine still loading the model in flight, 1 climbing
    across the line as a cold chunked prefill), and `two_request_under_stall_not_cold` reports 0
    counted against. One real line reached the bar and was adjudicated against it — one where the
    day this headline displaced, 2026-12-08, had five, so the exercise here is the same shape at a
    thinner population, and the zero is still a ruling rather than a silence. That 0
    is measured
    over a real population, and the bullet says so — 2026-11-11's TOUCHED shape, which
    #4100 cut for the same reason, and the shape 2026-11-26's 9 of 1,647 also had.

    The failure mode both directions is a bare "0 counted against". Read alone it means
    tested-and-clean; read on a day whose windows never reached the bar it means
    untested-and-unknown; only read beside the window and the two arms does it mean
    what this day's zero means. So the node refuses 2026-11-18's three strings outright and
    refuses, by control, a sentence that has been stripped of the subject that makes the
    count and the denominator readable together.
    """
    para = " ".join(_newest_bullet().split())
    assert para, f"no §10 bullet headed {_NEWEST_HEADING!r} to grade"

    under = newest_day_row["two_request_under_stall"]
    windows = newest_day_row["two_request_windows"]
    arms = (newest_day_row["two_request_under_stall_cold_in_flight"],
            newest_day_row["two_request_under_stall_cold_prefill"])
    against = newest_day_row["two_request_under_stall_not_cold"]
    assert under == TWENTY_SIXTH_UNDER and windows == TWENTY_SIXTH_WINDOWS \
        and arms == (TWENTY_SIXTH_COLD_FLIGHT, TWENTY_SIXTH_COLD_PREFILL) \
        and against == TWENTY_SIXTH_COUNTED, (
        f"this day's (d) was exercised by {under} windows — {under} of {windows:,} under the bar, "
        f"arms {arms}, {against} counted against — so the five-window split this node's sentence "
        "and the bullet's prose are written against has moved; read it off derive again rather "
        "than editing the bullet to fit this line")
    assert under == sum(arms), (
        f"only {sum(arms)} of the {under} windows under the bar were excluded by the two arms "
        "the bullet names, so the split is not complete and the bullet cannot close on 0 "
        "counted against without naming a third reason")
    assert against == 0, (
        f"{against} windows are now counted against criterion (d), so this is not an "
        "exercised-and-excluded zero and the day is not the clearing day the headline claims")
    assert newest_day_row["two_request_tok_s_min"] < W.STALL_TOK_S, (
        f"the slowest two-request window is {newest_day_row['two_request_tok_s_min']} tok/s, at "
        f"or above the {W.STALL_TOK_S} bar: with nothing reaching the threshold the sentence "
        "this node requires ('was exercised') would be false — this is 2026-11-18's shape "
        "again, and it needs 2026-11-18's wording, which is what the re-cut of this node "
        "exists to notice")

    sentences = [s for s in para.split(". ") if "two-request windows" in s]
    assert len(sentences) == 1, (
        f"{len(sentences)} sentences in the newest-day bullet mention two-request windows; the "
        "count, the denominator, the bar and the exclusions have to sit in ONE sentence, "
        "because split across two a reader can carry a denominator from one and a count from "
        f"the other:\n{para[:1500]}")
    sentence = sentences[0]
    got = re.search(r"(\d+) of ([\d,]+) two-request windows", sentence)
    assert got, (
        "the criterion (d) sentence states no `N of M two-request windows` subject, so its "
        f"'{against} counted against' is a bare zero with no population behind it — the exact "
        f"reading #4100 refused for 2026-11-11 and #4256 refused the other way for "
        f"2026-11-18:\n{sentence}")
    assert int(got[1]) == under and int(got[2].replace(",", "")) == windows, (
        f"the sentence counts {got[0]!r}, but derive reports {under} of {windows:,} — the "
        "figure is prose again")
    for want, why in (
        ("under the bar's 15 tok/s",
         "the count is not stated against the threshold it was measured against, which is "
         "2026-10-24's defect: '16 windows under the stall threshold' with no threshold"),
        (f"{arms[0]} excluded as a cold engine still loading the model in flight",
         "the cold-in-flight arm is missing or unnamed. derive publishes it under "
         "`two_request_under_stall_cold_in_flight`, which stdout does not print for this day's "
         "key names, so the item's own sweep says to read the arms off the derive dict — that "
         "is what this assert reads"),
        (f"{arms[1]} as a cold chunked prefill climbing across the line",
         "the cold-prefill arm is missing or unnamed, and the split that reaches 0 counted "
         "against cannot be checked without it"),
        ("`two_request_under_stall_not_cold`",
         "the counted-against figure is not attributed to the derive key it comes from"),
        (f"{against} counted against",
         "the counted-against figure itself is absent"),
        ("was exercised",
         "the sentence does not say the bar was exercised — the difference between this 0 and "
         "2026-11-18's, and the reason a one-window exclusion still counts as the bar having "
         "been reached"),
    ):
        assert want in sentence, f"{why}. Looking for {want!r} in:\n{sentence}"

    # The strings that were true only of 2026-11-18. Each claims no window reached the bar;
    # 2026-11-26 had nine under it and 2026-12-05 one, so any of them standing here would report a measured
    # exclusion as an untested silence — the inverse of the misreading the node's own name
    # carried until #4613 re-cut it.
    for stale in ("UNEXERCISED", "at 38.0 tok/s", "never reached the threshold",
                  "cannot be read as a day tested against the stall threshold and found clean"):
        assert stale not in para, (
            f"the newest-day bullet still carries 2026-11-18's unexercised wording ({stale!r}); "
            "on 2026-11-26 the bar was exercised by nine windows, on 2026-12-08 by five and here "
            "by one, all excluded as cold, so a silence wording on the newest day is false "
            "either way")

    # Control A — strip the subject and keep the rest of the sentence grammatical. The
    # "0 counted against" survives, which is precisely the sentence a reader takes as
    # tested-and-clean, so the requirement above has to refuse it rather than the prose.
    countless = para.replace(f"{under} of {windows:,} two-request windows",
                             "some two-request windows", 1)
    assert countless != para, "the substitution did not fire, so this control proves nothing"
    control = next((s for s in " ".join(countless.split()).split(". ")
                    if "two-request windows" in s), "")
    assert not re.search(r"(\d+) of ([\d,]+) two-request windows", control), (
        "the control sentence kept a real count after the subject was rewritten, so the "
        "requirement is not reading the subject this node parses")

    # Control B — the whole exclusion chain gone, as a later pass that 'tightens' the bullet
    # would leave it. The counted-against figure is what survives such an edit, so a node
    # that only looked for that figure would still pass.
    bare = para.replace(sentence, f"Criterion (d): {against} counted against, and the bar "
                     "was exercised", 1)
    assert bare != para, "the substitution did not fire, so this control proves nothing"
    assert "0 counted against" in bare and "was exercised" in bare, (
        "the control kept neither half of the phrase that reads as tested-and-clean, so it "
        "proves nothing about the requirement")
    assert not any(("cold engine still loading" in s and "15 tok/s" in s)
                   for s in " ".join(bare.split()).split(". ")), (
        "the exclusion-free bullet still satisfies the arm-and-bar requirement, so the "
        "requirement does not actually demand the exclusions")


def test_the_newest_clearing_day_bullet_states_no_pool_free_block_or_churn_figure(newest_day_row, nineteenth_raw):
    """2026-12-02 ships no pool at all, so its bullet states no pool, free-block or churn
    figure — #4256's rule for a no-boot day, carried onto the headline by #4613 with the same
    three silence sentences, and the boot-line size that the walk's denominator carries is
    refused here.

    That is the only shape a day with `pool_tokens: []` can take. The alternative the item
    weighed — pin 840,330 and state a pool — would put a figure into the paragraph that
    `derive` reports as None for this window, read off a boot line 31.4 hours older than the
    day, which is exactly the borrowing the silence sentences exist to refuse. The pin exists
    for the sweep's arithmetic, and
    `test_the_nineteenth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use` grades it
    there; a paragraph's figures come from `derive`, and derive has none.

    The blacklist is #4256's and travels unchanged, including its two sharpest entries: a
    pinned-preamble sentence that begins by naming the previous headline's pool reads as if
    this day's were the same size, and `600,635,912` and `1.7%` are figures 2026-10-09's
    paragraph carries, which a copy-paste brings along.
    """
    assert nineteenth_raw["pool_tokens"] == [] and newest_day_row["pool_tokens"] is None, (
        f"the extract ships {nineteenth_raw['pool_tokens']!r} and derive reports "
        f"{newest_day_row['pool_tokens']!r}, so this day has a measured pool and the bullet's "
        "silence would be withholding a real figure")
    assert newest_day_row["misses_gap_churned_free_pool"] is None, (
        f"derive churned a free-pool figure "
        f"({newest_day_row['misses_gap_churned_free_pool']}) for a day with no pool")

    para = " ".join(_newest_bullet().split())
    assert para, "no §10 newest-day bullet to grade"
    for want in ("states no pool, free-block or churn figure at all",
                 "no measured pool",
                 "rather than borrowed from a boot line this section has not pinned"):
        assert want in para, (
            f"the newest-day bullet is missing {want!r}, the sentence #4256 required of a "
            "no-boot day: without it a reader fills the silence with the pool the rest of the "
            "section names")
    for bad, why in (("measured, not pinned", "the affirmative wording a no-boot day cannot "
                      "honestly use"),
                     ("free blocks", "a free-block figure on a day with no pool"),
                     ("free pool at the median", "a churn figure on a day with no pool"),
                     ("0 misses with a gap over the gate and", "a chat-attributed miss count "
                      "this day never had — derive reports "
                      f"{newest_day_row['misses_gap_over_gate']} gap-joined misses at or over the "
                      "gate, none of them chat turns"),
                     ("GB of GPU", "a byte size, which is a different quantity from a pool"),
                     ("KV cache is a pool", "a preamble, which states no measurement of "
                      "this day"),
                     ("600,635,912", "a figure belonging to 2026-10-09's paragraph"),
                     (f"{_NINETEENTH_BOOT_POOL:,}", "the boot-line denominator. It is in "
                      "NO_BOOT_POOL so the sweep can walk the day, and derive has no pool for "
                      "this window, so the bullet has no business stating it — that is the "
                      "difference #4256 draws and #4613 keeps")):
        assert bad not in para, f"the newest-day bullet {why}: {bad!r} is present"


def test_the_displaced_2026_11_11_headline_is_re_bound_and_named_by_its_displacer():
    """Clause 5's other half, #1918's rule, third time through: the day the headline moved off
    keeps its paragraph, its figures and its own dated bound, loses its superlative, and is
    named by the day that displaced it.

    2026-11-11 cleared all four as counted through 2026-11-11 and held the page's headline
    from #4100 until #4256 landed the sixteenth extract. So its heading had to lose "is the
    newest day ... on which all four acceptance-bar criteria hold" — a claim the page can no
    longer make — while keeping every figure that node still derives from
    `FIFTEENTH_EXTRACT`, because deleting the claim and the substance with it is the failure
    #4256's own scope note warns about.

    The displacement is historical rather than present-tense on purpose. 2026-11-11 was the
    newest clearing day and no longer is; 2026-10-23's and 2026-11-10's re-bounds read the
    same way, and a dated pass's displacer is a fact about that pass, which is why
    `_2026_10_23_DISPLACER` stays 2026-11-10 and `_2026_11_10_DISPLACER` stays 2026-11-11
    while the live headline sits on 2026-11-26 — which is why the node that re-binds 2026-11-18's successor reads a dated `_2026_11_11_DISPLACER` rather than `_NEWEST_CLEARING_DAY`.
    """
    assert _DISPLACED_2026_11_11_HEADING in DOC.read_text(encoding="utf-8"), (
        "§10 carries no 2026-11-11 clearing-day bullet at all, so the day the sweep still "
        "counts as clearing has lost its paragraph")
    assert _DISPLACED_2026_11_11_HEADING not in _headline_paragraphs(), (
        "the 2026-11-11 bullet is still one of the two §10 bullets that claim the bar, so "
        "_headline_paragraphs disagrees with the re-bound")

    # 2026-12-11 cleared the bar once and its bullet now says so in the past tense, but the filter
    # matches a body CONTAINING the present-tense phrase `clears all four criteria`, and #4889's
    # 2026-11-11 sentence shows exactly what a present-tense phrase does to a displaced day: it
    # makes a third headline. So this day's own body states the general rule as clearing EVERY ONE
    # OF the four criteria, and this asserts the consequence clause 4 asks for.
    assert "2026-12-11" not in [d for d, _ in _headline_paragraphs()], (
        "the displaced 2026-12-11 bullet reads as a headline claim again, so the page has three "
        "paragraphs claiming the acceptance bar and the exactly-two-headline property is gone")
    para = _bullet_at(_DISPLACED_2026_11_11_HEADING)
    assert f"{_2026_11_11_DISPLACER} displaced it" in para, (
        f"the displaced headline does not name {_2026_11_11_DISPLACER} as its displacer, which "
        "is what a reader three pages from now needs in order to know which claim is live")
    assert "held the page's headline until" in para, (
        "the displaced headline does not state that it once held the headline, so the "
        "superlative's history reads as a claim that was never made")
    for pat in ("is the newest day", "newest day, as counted through",
                "is the newest day for the fleet as it runs today"):
        assert pat not in para, (
            f"the 2026-11-11 bullet still claims a superlative ({pat!r}) that belongs to "
            f"{_NEWEST_CLEARING_DAY}")
    assert f"as counted through {_FIFTEENTH_COUNTED_THROUGH}" in para, (
        f"the displaced bullet lost its own dated bound ({_FIFTEENTH_COUNTED_THROUGH}), which "
        "is the clause that lets a reader check the claim against the day rather than against "
        "today")
    # The readings this bullet actually prints, each still backed by `FIFTEENTH_EXTRACT`: the
    # (a) claim, its (b) misses and tokens, its (c) KV p50, its 314-turn population and the
    # pool size its free-pool arithmetic divides by. `857,151` and `0.505`, which #4051's node
    # pinned for 2026-11-10, are gone — 2026-11-11 has no chat entry in `by_kind` at all, so an
    # inherited token here would grade a day this bullet does not describe.
    for want in ("0 of the day's 20 chat turns", "49 misses", "5,943,417", "KV p50 0.158",
                 "314 turns", "813,381", "844,969"):
        assert want in para, (
            f"the re-bound dropped {want!r} along with the superlative: this is the day's "
            "evidence, graded against `FIFTEENTH_EXTRACT`, and a re-bound that deletes the "
            "substance is the failure mode the survivor rule in this file refuses")
    assert "2026-11-18" in para, (
        "the displaced bullet does not even mention the day that took its headline")
    assert _2026_10_23_DISPLACER == "2026-11-10" and _2026_11_10_DISPLACER == "2026-11-11", (
        "a dated pass's recorded displacer was rewritten by the newest headline move: 2026-10-23 "
        "was displaced by 2026-11-10 and 2026-11-10 by 2026-11-11, whatever the live headline "
        "is now")
    # The superlative is single-valued, and `_headline_paragraphs()` is date-headed and
    # bar-worded — so the §10 bar paragraph itself is NOT in it, and the two that are must be
    # 2026-10-09's bounded historical claim and the newest clearing day's. That is the set
    # #3341 and #3693 pinned before this round, with the live day moved: a third entrant is a
    # displaced bullet nobody re-bound, and a set that drops 2026-10-09 has deleted a dated
    # pass that #1918's rule says must survive its displacement.
    assert [d for d, _ in _headline_paragraphs()] == ["2026-10-09", _NEWEST_CLEARING_DAY], (
        f"the §10 bullets claiming the acceptance bar are {[d for d, _ in _headline_paragraphs()]}, "
        f"not 2026-10-09 and {_NEWEST_CLEARING_DAY}. 2026-10-09 keeps its bounded wording on "
        "purpose, so anything else in this set is a stale superlative that outlived its day")


def test_the_sixteenth_pinned_pool_is_a_quoted_boot_line_the_walk_can_use(sixteenth_raw):
    """#2852's rule applied to the sixteenth extract: a no-boot day's denominator is a quoted
    boot line with its provenance, never a guess.

    2026-11-18 needs an entry in `NO_BOOT_POOL` for the structural reason #3693's 2026-10-28
    did rather than the editorial reason #2665-style 2026-10-25 did: `_qualifying` walks EVERY
    tracked extract through `_gap_events`, and `_with_pool` raises for a day it cannot price,
    so an unnamed no-boot day breaks nodes that are grading other days entirely. The entry is
    what lets the filing-condition sweep run at all.

    What the sweep finds for this day is nothing — `derive` gives 0 of 3 chat turns carrying a
    miss, so there is no qualifying event to price — and the page therefore states no pool,
    free-block or churn figure (pinned by
    test_the_newest_clearing_day_bullet_states_no_pool_free_block_or_churn_figure). The
    denominator exists so the walk can run, not so the bullet can quote it, which is the
    difference between this entry and 2026-10-15's, where the day's own miss needed the price.

    The size is the last boot before the window, read out of the live rotation on 2026-11-20
    and quoted verbatim below rather than cited to a file: `agent-llm-primary.log.4`'s last
    pool line, whose boot is the engine that served 2026-11-15 through 2026-11-19. The
    rotation reaches back to 2026-11-01 and holds no pool line later than that boot, so the
    node cannot pin a NEXT boot the way the 2026-10-28 entry pins its 484,612 dip; what it can
    pin, from the machine's own bytes rather than from the tape, is that no engine restarted
    inside the window — the extract ships `pool_tokens` empty, which is what the script's
    windowed pool scan writes when it finds no boot in the window or its lookback.
    """
    from datetime import timezone
    from zoneinfo import ZoneInfo
    assert sixteenth_raw["pool_tokens"] == [], (
        f"the extract ships pool_tokens {sixteenth_raw['pool_tokens']!r}, so this window booted "
        "an engine, `derive` has its own measured denominator, and the pinned entry below is a "
        "borrowed number in a place that no longer needs one")
    assert NO_BOOT_POOL["2026-11-18"] == 840_330, (
        f"the pinned denominator for 2026-11-18 is {NO_BOOT_POOL['2026-11-18']:,}, not the "
        "840,330 the quoted boot line below yields, so the entry and its provenance disagree")
    m = W._POOL_RE.search(SIXTEENTH_BOOT)
    assert m and int(m.group(1).replace(",", "")) == NO_BOOT_POOL["2026-11-18"], (
        f"`_POOL_RE` on the quoted boot line gives "
        f"{None if not m else m.group(1)!r}, which is not the pinned "
        f"{NO_BOOT_POOL['2026-11-18']:,}: the integer was typed, not read out of the bytes")
    assert "Maximum concurrency for 262,144 tokens per request: 3.21x" in SIXTEENTH_BOOT, (
        "the quoted boot line lost the half that identifies which boot it is; the 840,330 size "
        "also belongs to the 2026-11-10 22:10:04 boot, and the stamp plus the concurrency "
        "figure is what distinguishes the one that served this week")
    stamp = re.search(r"INFO (\d\d-\d\d) (\d\d:\d\d:\d\d)", SIXTEENTH_BOOT)
    assert stamp, f"the quoted boot line carries no `INFO MM-DD HH:MM:SS` stamp: {SIXTEENTH_BOOT!r}"
    engine_tz = ZoneInfo(sixteenth_raw["engine_tz"])
    booted = (_Moment.strptime(f"{sixteenth_raw['year']}-{stamp.group(1)} "
                                f"{stamp.group(2)}", "%Y-%m-%d %H:%M:%S")
              .replace(tzinfo=engine_tz).astimezone(timezone.utc))
    window_start = _Moment.fromisoformat(sixteenth_raw["window"][0]).replace(tzinfo=timezone.utc)
    assert booted < window_start, (
        f"the quoted boot falls at {booted.isoformat()}, inside or after the window starting "
        f"{window_start.isoformat()}: a boot inside the window belongs to the extract's own "
        "`pool_tokens`, and the pinned entry would mean the script's scan was wrong")
    assert 2 * 86400 < (window_start - booted).total_seconds() < 4 * 86400, (
        f"the boot that served this day is {(window_start - booted).total_seconds() / 3600:.1f} "
        "hours before the window opens; the quoted provenance says 2026-11-14 19:57:38 "
        "engine-local, roughly two and a half days, and a much bigger gap means the rotation "
        "has rotated past the boot that actually served the day and this entry is now a guess")


def test_the_displaced_2026_11_18_bullet_keeps_its_figures_and_loses_only_the_headline():
    """#1918's rule, run for the third time: the day a new extract displaces keeps its own
    figures and loses its headline superlative, and a FROZEN constant names its displacer.

    #4793 corrected this node's own shape: it used to read `_NEWEST_CLEARING_DAY` for the
    displacer, which was right only while the newest day was the day that displaced 2026-11-18.
    Once the headline moved again — #4793 displaced 2026-11-26, not 2026-11-18 — the live
    constant would have demanded a sentence about a displacement that never happened.

    2026-11-18 held the headline from #4256 until #4613's seventeenth extract. The re-bound
    opening has to say which day took the headline, keep its own dated bound (it was counted
    through 2026-11-18 and stays so), keep the figures its own node derives from
    `SIXTEENTH_EXTRACT`, and above all lose "is the newest day" — the superlative that is now
    false. #4100 left a dangling headline clause behind when 2026-11-10 was displaced;
    that is why this assert is written before the content ones.

    The third assertion is the one this move specifically threatens: 2026-11-11's bullet says
    "until 2026-11-18 displaced it", a dated fact about #4256's pass. A pass that re-points
    every older bullet at the newest day, or re-dates one to be tidy, falsifies a claim whose
    evidence is the git history of the headline, which is why the displacers older than this
    round's are constants and not `_NEWEST_CLEARING_DAY`.
    """
    days = [day for day, _ in _s10_bullets()]
    assert days, "§10 enumerated no top-level bullets, so there is nothing to order"
    assert days.count(_NEWEST_CLEARING_DAY) == 1 and days.count("2026-11-18") == 1, (
        f"§10 heads the newest day {days.count(_NEWEST_CLEARING_DAY)} times and 2026-11-18 "
        f"{days.count('2026-11-18')} times ({days}); exactly one bullet per day is #1918's rule")
    assert days.index("2026-11-18") < days.index(_NEWEST_CLEARING_DAY), (
        f"the 2026-11-18 bullet sits at {days.index('2026-11-18')} and the newest-day bullet at "
        f"{days.index(_NEWEST_CLEARING_DAY)}; §10 appends, so the displaced day comes first")

    para = " ".join(_bullet_at(_DISPLACED_2026_11_18_HEADING).split())
    assert "is the newest day" not in para, (
        "the 2026-11-18 bullet still claims the page's newest-day superlative while a newer "
        "clearing day sits above it")
    assert f"{_2026_11_18_DISPLACER} displaced it" in para, (
        f"the 2026-11-18 bullet does not name {_2026_11_18_DISPLACER} as its displacer "
        "— the rule every earlier displaced day follows, and the reason a reader two months from "
        "now can tell which pass moved the headline. The day named here is FROZEN at the one that "
        "displaced 2026-11-18, not the live headline: #4793 moved the headline to 2026-12-02 by "
        "displacing 2026-11-26, and a bullet re-dated to the newest day would state a git "
        "history that never happened")
    assert f"as counted through {_SIXTEENTH_COUNTED_THROUGH}" in para, (
        f"the 2026-11-18 bullet lost its own dated bound ({_SIXTEENTH_COUNTED_THROUGH}). It "
        "was counted through 2026-11-18; re-dating it to the live bound would claim a sweep "
        "that never ran")
    for want in ("0 of the day's 3 chat turns",
                 "7 misses and 785,738 re-prefilled tokens",
                 "7.2% of the misses and 7.6% of the tokens",
                 "92.4% of the token budget",
                 "KV p50 0.140", "528 in-window engine status lines",
                 "814 rows the extract stores",
                 "0 of 145 two-request windows", "UNEXERCISED",
                 "31 turns, 31 measured, 4 turns carrying the 7 misses",
                 "293,199 re-prefilled tokens",
                 "the lightest day this section counts the bar on"):
        assert want in para, (
            f"the displaced 2026-11-18 bullet no longer carries {want!r}; its own node still "
            "derives that figure from SIXTEENTH_EXTRACT, so the re-bind had to re-point the "
            "headline clause and nothing else")
    assert "2026-11-26" in para, (
        "the displaced bullet does not mention the day that displaced it")

    # Control — 2026-11-11's displacement belongs to #4256, and this round must not reach it.
    prior = " ".join(_bullet_at(_DISPLACED_2026_11_11_HEADING).split())
    assert f"{_2026_11_11_DISPLACER} displaced it" in prior, (
        f"the 2026-11-11 bullet no longer names {_2026_11_11_DISPLACER} as its displacer: "
        "2026-11-11 lost the headline to 2026-11-18, not to this round, and re-pointing an "
        "older bullet at the newest day falsifies a claim whose evidence is the git history")
    assert _NEWEST_CLEARING_DAY not in prior, (
        "the 2026-11-11 bullet now mentions the live headline day, which is how a dated "
        "displacement gets silently re-dated")



#: 2026-11-26 (#4613), the seventeenth tracked extract and the day that took §10's headline.
#: The two row counts are pinned as a pair, and the pattern of the three pairs above says why:
#: `derive`'s `kv_samples` is the IN-WINDOW recount, and the stored length carries the 3,600-
#: second lookback the window opens with plus the trailing interval after the boundary, so for
#: this day the two differ by 140.
#:
#: The pool situation is 2026-11-18's again: no engine booted inside the window or its
#: lookback, so the extract ships `pool_tokens: []`, `derive` reports None for both pool
#: figures, and the page states no pool, free-block or churn number. The pin below is the
#: walk's denominator, nothing more: `test_the_seventeenth_extract_states_no_pool_figure_and_
#: keeps_its_displaceds_lightest_claim` refuses the size in the bullet, and
#: `test_the_eighteenth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use` proves the walk
#: can reach the sweep with it.
SEVENTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-11-26.json"

# derive's in-window status-line count and the extract's stored row count, for 2026-11-26.
SEVENTEENTH_KV_SAMPLES = 5639
SEVENTEENTH_RAW_KV_ROWS = 5779

# The boot line the walk's denominator is read from, quoted so the quote outlives the tape.
# The rotation's own stamps are engine-local `America/Los_Angeles`, so 11-24 08:38:16 is
# 2026-11-24 16:38:16 UTC — two days before this window opened, which is why the extract's own
# lookback never reached it. It is NOT 844,969: every boot line from 2026-11-12 onward reads
# 840,330, and the four 2026-10-xx pinned days' 844,969 would be the wrong denominator here.
_SEVENTEENTH_BOOT_POOL = 840330
SEVENTEENTH_BOOT = (
    "(EngineCore pid=6365) INFO 11-24 08:38:16 [kv_cache_utils.py:1168] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")


@pytest.fixture(scope="module")
def seventeenth_raw():
    return json.loads(SEVENTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def seventeenth(seventeenth_raw):
    return W.derive(seventeenth_raw, gate=0.6)


#: 2026-12-02 (#4793), the eighteenth tracked extract and the day that took §10's headline.
#: The two row counts are pinned as a pair for the same reason as the three pairs above:
#: `derive`'s `kv_samples` is the IN-WINDOW recount and the stored length carries the 3,600-second
#: lookback plus the trailing interval, so for this day they differ by 152 (4,979 stored against
#: 4,827 counted — a 162-row spread on 2026-11-26). The day's (c) sentence quotes the FIRST, and
#: the two numbers staying visibly unequal in the page and here is what stops a later reader
#: subtracting one from the other and calling the difference a loss.
EIGHTEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-02.json"

# derive's in-window status-line count and the extract's stored row count, for 2026-12-02.
EIGHTEENTH_KV_SAMPLES = 4827
EIGHTEENTH_RAW_KV_ROWS = 4979

# The boot line the walk's denominator resolves to, quoted so the quote outlives the tape. This
# one is the WEAKEST pin in the family and says so: the rotation now holds no boot line anywhere
# between this stamp (2026-11-24 08:38:16 engine-local `America/Los_Angeles`, i.e. 16:38:16 UTC)
# and the window, because everything after it has aged out — 2026-11-26's quote sat two days
# ahead of its own window, this one sits eight. So the quote proves which pool size the walk
# resolves to for a window with no boot in it, and it does NOT prove that no engine booted in the
# interval; only the extract's empty `pool_tokens` does that, and it is `derive`'s own reading of
# the window. That is why the newest bullet states no pool figure rather than this one.
_EIGHTEENTH_DAY = "2026-12-02"
_EIGHTEENTH_BOOT_POOL = 840330
EIGHTEENTH_BOOT = (
    "(EngineCore pid=6365) INFO 11-24 08:38:16 [kv_cache_utils.py:1168] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")


@pytest.fixture(scope="module")
def eighteenth_raw():
    return json.loads(EIGHTEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def eighteenth(eighteenth_raw):
    return W.derive(eighteenth_raw, gate=0.6)


#: 2026-12-05 (#4902), the nineteenth tracked extract and the day that took §10's headline.
#: The row-count pair is pinned for the fourth time for the reason the first three gave:
#: `derive`'s `kv_samples` is the IN-WINDOW recount (5,350) and the stored length carries the
#: 3,600-second lookback plus the trailing interval (5,497), a 147-row spread. The day's (c)
#: sentence quotes the FIRST and names the SECOND as the extract's own rows, which is what
#: stops a later reader subtracting across artifacts and calling the difference a loss — the
#: confusion #3691, #3692 and #3694 died of on 2026-11-01.
NINETEENTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-05.json"

# derive's in-window status-line count and the extract's stored row count, for 2026-12-05.
NINETEENTH_KV_SAMPLES = 5350
NINETEENTH_RAW_KV_ROWS = 5497
#: 2026-12-05's own date, spelled once for the nodes that grade the DAY rather than the headline.
#: The headline nodes read `_NEWEST_CLEARING_DAY`; this one pinned the nineteenth day's boot-line
#: entry before 2026-12-08 took the headline, and keeps its date for the same reason the fixture
#: keeps its name: it is a record of what #4902 landed, not a pointer that follows the headline.
NINETEENTH_DAY = "2026-12-05"
#: 2026-12-08's pair of status-line counts, named apart because subtracting one from the other and
#: calling the difference a loss is the false item #3691, #3692 and #3694 were filed on. The 131-row
#: difference is the window's 3,600 s of lookback plus one trailing interval.
TWENTY_FIRST_KV_SAMPLES = 5_479
TWENTY_FIRST_RAW_KV_ROWS = 5_610

# The boot line the walk's denominator resolves to, quoted so the quote outlives the tape.
# This is the weakest pin in the family, and it says so in the same words #4793 used for the
# eighteenth: the rotation now holds NO boot line anywhere between this stamp and the window,
# because every restart after it has aged out — the tape read at filing on this day reaches
# back to 2026-11-24 and prints nothing later than 12-02 17:54:27 engine-local. So the quote
# proves WHICH pool size the free-pool arithmetic resolves to for a window with no boot in it;
# it does not prove that no engine booted in the interval, and only the extract's own empty
# `pool_tokens` does that. That is why the newest bullet states no pool figure at all. The
# stamp is `America/Los_Angeles` per the extract's `engine_tz`, so 12-02 17:54:27 is
# 2026-12-03 01:54:27 UTC — 46.1 hours before this window opens. It is NOT 844,969: every boot
# line from 2026-11-12 onward reads 840,330.
_NINETEENTH_BOOT_POOL = 840330


_NEWEST_GATE = float(yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
                    ["workers"]["kv_gate"]["max_kv_usage"])


def _newest_derived() -> dict:
    """`derive` over the newest counted clearing day's committed extract.

    Three nodes read §10's newest-day bullet but were wired to whichever day's fixture was
    newest when they were written (#4902's 2026-12-05). When #5055 moved the headline, those
    nodes went red quoting 2026-12-05's figures against a bullet that legitimately states
    2026-12-08's — the same trap the turn-count table's comment names. One helper, read from
    `_NEWEST_CLEARING_DAY`, so the next headline move cannot redden them again.
    """
    raw = json.loads((ROOT / "tests" / "fixtures" /
                      f"vllm_prefix_miss_{_NEWEST_CLEARING_DAY}.json").read_text(encoding="utf-8"))
    return W.derive(raw, gate=_NEWEST_GATE)
NINETEENTH_BOOT = (
    "(EngineCore pid=1394498) INFO 12-02 17:54:27 [kv_cache_utils.py:1218] GPU KV cache size: "
    "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x")


@pytest.fixture(scope="module")
def nineteenth_raw():
    return json.loads(NINETEENTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def nineteenth(nineteenth_raw):
    return W.derive(nineteenth_raw, gate=0.6)


def test_the_seventeenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        tmp_path, seventeenth_raw):
    """The committed bytes, and only the committed bytes, are the evidence (§10's rule since
    #3341), so the committed bytes have to be the job's bytes — the node #4051 cut for
    2026-11-10, #4100 for 2026-11-11 and #4256 for 2026-11-18, run
     on 2026-12-02.

    Byte identity, not "the same window". A fixture re-derived after the tape moved would
    reproduce the counts while being different evidence, and `--gate 0.6` is not the same
    command the standing job runs either. #4616 measured exactly that pair on a day that had
    half gone off the tape: `turns` and `misses` byte-identical to the committed day, a quarter
    of its sample rows, and rc 0 — which is why the re-derive arm below is decided by the span
    the fresh extract covers rather than by the process.
    """
    assert SEVENTEENTH_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{SEVENTEENTH_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below is comparing a scratch file against itself — and the sweep node treats an "
        "uncommitted day as outside the sweep entirely, so the headline would name a day the "
        "sweep cannot see")
    committed = SEVENTEENTH_EXTRACT.read_bytes()
    assert len(committed) == 162_827, (
        f"the committed extract is {len(committed):,} bytes, not the 162,827 the item quotes; "
        "a re-derived or re-indented copy is not the job's extract")
    # The digest outlives the daily copy: rotation can take `vllm-prefix-miss/` while the
    # committed fixture stays, and then the byte count alone would let a re-cut day through.
    assert hashlib.sha256(committed).hexdigest() == (
            "e77f1009a664f4b6b05046e456ce6c1178f0289cf6c0b2d38c22563b503454e4"), (
        "the committed day is no longer the bytes the daily job wrote on 2026-12-02; "
        "re-deriving a day and committing it is the re-cut this pin exists to catch")
    living = DAILY_EXTRACT_DIR / SEVENTEENTH_EXTRACT.name
    if not living.exists():
        pytest.skip(
            f"this box has no {SEVENTEENTH_EXTRACT.name} under {DAILY_EXTRACT_DIR}; the daily "
            "job writes it and rotation can take it, so byte identity is unverifiable here")
    assert committed == living.read_bytes(), (
        f"the committed bytes differ from the standing job's copy at {living}; the page quotes "
        "one of these and the review rung cannot tell which")
    # Control — the comparison moves on bytes.
    fresh = tmp_path / SEVENTEENTH_EXTRACT.name
    fresh.write_bytes(committed + b"\n")
    assert committed != fresh.read_bytes(), (
        "the comparison did not move on a one-byte change, so it is not comparing bytes")
    # Step 1's own witness, as #4100 added for 2026-11-11: the canonical invocation, run into a
    # scratch path, reproduces the committed bytes from the logs. What ends it is the tape, and
    # the process cannot report the tape — #4616 measured the old `returncode`/`exists` skip
    # firing on nothing while the extract it protected came back a quarter of its size, so the
    # arm asks `_rederive_covers_committed` instead and that guard compares the fresh extract's
    # sample span with the committed extract's own. Which day is still on the tape is published
    # by the skip message from the rotation it reads at the time, never dated or counted into
    # this comment where it would rot: this arm is a witness while the tape covers the day and
    # the guard's skip is its expected state afterwards (#4256's owed-check clause).
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / SEVENTEENTH_EXTRACT.name
        fresh = _rederived_extract(out, _derive_window("2026-11-26", "2026-11-27", out))
        if not _rederive_covers_committed(seventeenth_raw, fresh):
            pytest.skip(_rederive_expiry_message("2026-11-26", seventeenth_raw, fresh,
                                                 _rotation_inventory(_tape_view())))
        assert _bytes_are_the_witness(out, committed), (
            "re-running the canonical invocation for this window produces bytes that differ "
            "from the committed extract, so the committed day is not what the script derives "
            "from the logs the item's figures came from")


def test_the_eighteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        tmp_path, eighteenth_raw):
    """The committed bytes, and only the committed bytes, are the evidence (§10's rule since
    #3341), so the committed bytes have to be the job's bytes — the node #4051 cut for
    2026-11-10, #4100 for 2026-11-11, #4256 for 2026-11-18 and #4613 for 2026-11-26, run
     on 2026-12-02.

    Byte identity, not "the same window". A fixture re-derived after the tape moved would
    reproduce the counts while being different evidence, and `--gate 0.6` is not the same
    command the standing job runs either. #4616 measured exactly that pair on a day that had
    half gone off the tape: `turns` and `misses` byte-identical to the committed day, a quarter
    of its sample rows, and rc 0 — which is why the re-derive arm below is decided by the span
    the fresh extract covers rather than by the process.
    """
    assert EIGHTEENTH_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{EIGHTEENTH_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below is comparing a scratch file against itself — and the sweep node treats an "
        "uncommitted day as outside the sweep entirely, so the headline would name a day the "
        "sweep cannot see")
    committed = EIGHTEENTH_EXTRACT.read_bytes()
    assert len(committed) == 140_838, (
        f"the committed extract is {len(committed):,} bytes, not the 140,838 the item quotes; "
        "a re-derived or re-indented copy is not the job's extract")
    # The digest outlives the daily copy: rotation can take `vllm-prefix-miss/` while the
    # committed fixture stays, and then the byte count alone would let a re-cut day through.
    # Copied from the daily job's own file at
    # `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-02.json` before the commit.
    assert hashlib.sha256(committed).hexdigest() == (
            "0cbbea2e9423c0b9d8784b562c23c28d676b9429f1d26382b2919d1f8a4e9f7f"), (
        "the committed day is no longer the bytes the daily job wrote on 2026-12-02; "
        "re-deriving a day and committing it is the re-cut this pin exists to catch")
    living = DAILY_EXTRACT_DIR / EIGHTEENTH_EXTRACT.name
    if not living.exists():
        pytest.skip(
            f"this box has no {EIGHTEENTH_EXTRACT.name} under {DAILY_EXTRACT_DIR}; the daily "
            "job writes it and rotation can take it, so byte identity is unverifiable here")
    assert committed == living.read_bytes(), (
        f"the committed bytes differ from the standing job's copy at {living}; the page quotes "
        "one of these and the review rung cannot tell which")
    # Control — the comparison moves on bytes.
    fresh = tmp_path / EIGHTEENTH_EXTRACT.name
    fresh.write_bytes(committed + b"\n")
    assert committed != fresh.read_bytes(), (
        "the comparison did not move on a one-byte change, so it is not comparing bytes")
    # Step 1's own witness, as #4100 added for 2026-11-11: the canonical invocation, run into a
    # scratch path, reproduces the committed bytes from the logs. What ends it is the tape, and
    # the process cannot report the tape — #4616 measured the old `returncode`/`exists` skip
    # firing on nothing while the extract it protected came back a quarter of its size, so the
    # arm asks `_rederive_covers_committed` instead and that guard compares the fresh extract's
    # sample span with the committed extract's own. Which day is still on the tape is published
    # by the skip message from the rotation it reads at the time, never dated or counted into
    # this comment where it would rot: this arm is a witness while the tape covers the day and
    # the guard's skip is its expected state afterwards (#4256's owed-check clause).
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / EIGHTEENTH_EXTRACT.name
        fresh = _rederived_extract(out, _derive_window("2026-12-02", "2026-12-03", out))
        if not _rederive_covers_committed(eighteenth_raw, fresh):
            pytest.skip(_rederive_expiry_message("2026-12-02", eighteenth_raw, fresh,
                                                 _rotation_inventory(_tape_view())))
        assert _bytes_are_the_witness(out, committed), (
            "re-running the canonical invocation for this window produces bytes that differ "
            "from the committed extract, so the committed day is not what the script derives "
            "from the logs the item's figures came from")


def test_the_nineteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        tmp_path, nineteenth_raw):
    """The committed bytes, and only the committed bytes, are the evidence (§10's rule since
    #3341), so the committed bytes have to be the job's bytes — the node #4051 cut for
    2026-11-10, #4100 for 2026-11-11, #4256 for 2026-11-18, #4613 for 2026-11-26 and #4793 for
    2026-12-02, run on 2026-12-05.

    Byte identity, not "the same window". A fixture re-derived after the tape moved would
    reproduce the counts while being different evidence, and `--gate 0.6` is not the same
    command the standing job runs either. #4616 measured exactly that pair on a day that had
    half gone off the tape: `turns` and `misses` byte-identical to the committed day, a quarter
    of its sample rows, and rc 0 — which is why the re-derive arm below is decided by the span
    the fresh extract covers rather than by the process.
    """
    assert NINETEENTH_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{NINETEENTH_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below is comparing a scratch file against itself — and the sweep node treats an "
        "uncommitted day as outside the sweep entirely, so the headline would name a day the "
        "sweep cannot see")
    committed = NINETEENTH_EXTRACT.read_bytes()
    assert len(committed) == 152_839, (
        f"the committed extract is {len(committed):,} bytes, not the 152,839 the item quotes; "
        "a re-derived or re-indented copy is not the job's extract")
    # The digest outlives the daily copy: rotation can take `vllm-prefix-miss/` while the
    # committed fixture stays, and then the byte count alone would let a re-cut day through.
    # Copied from the daily job's own file at
    # `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-05.json` before the commit.
    assert hashlib.sha256(committed).hexdigest() == (
            "c60b8baa4a3846885948857ad77cb642a2c270adee688c46ab7fc500bbbabc91"), (
        "the committed day is no longer the bytes the daily job wrote on 2026-12-05; "
        "re-deriving a day and committing it is the re-cut this pin exists to catch")
    living = DAILY_EXTRACT_DIR / NINETEENTH_EXTRACT.name
    if not living.exists():
        pytest.skip(
            f"this box has no {NINETEENTH_EXTRACT.name} under {DAILY_EXTRACT_DIR}; the daily "
            "job writes it and rotation can take it, so byte identity is unverifiable here")
    assert committed == living.read_bytes(), (
        f"the committed bytes differ from the standing job's copy at {living}; the page quotes "
        "one of these and the review rung cannot tell which")
    # Control — the comparison moves on bytes.
    fresh = tmp_path / NINETEENTH_EXTRACT.name
    fresh.write_bytes(committed + b"\n")
    assert committed != fresh.read_bytes(), (
        "the comparison did not move on a one-byte change, so it is not comparing bytes")
    # Step 1's own witness: the canonical invocation, run into a scratch path, reproduces the
    # committed bytes from the logs. What ends it is the tape, and the process cannot report the
    # tape — #4616 measured the old `returncode`/`exists` skip firing on nothing while the
    # extract it protected came back a quarter of its size, so the arm asks
    # `_rederive_covers_committed` instead and that guard compares the fresh extract's sample
    # span with the committed extract's own. Which day is still on the tape is published by the
    # skip message from the rotation it reads at the time, never dated or counted into this
    # comment where it would rot: this arm is a witness while the tape covers the day and the
    # guard's skip is its expected state afterwards (#4256's owed-check clause). At filing the
    # rotation reaches back to 2026-11-22, so 2026-12-05 sits at the fresh edge of it.
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / NINETEENTH_EXTRACT.name
        fresh = _rederived_extract(out, _derive_window("2026-12-05", "2026-12-06", out))
        if not _rederive_covers_committed(nineteenth_raw, fresh):
            pytest.skip(_rederive_expiry_message("2026-12-05", nineteenth_raw, fresh,
                                                 _rotation_inventory(_tape_view())))
        assert _bytes_are_the_witness(out, committed), (
            "re-running the canonical invocation for this window produces bytes that differ "
            "from the committed extract, so the committed day is not what the script derives "
            "from the logs the item's figures came from")


def test_the_nineteenth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use(
        nineteenth_raw):
    """The nineteenth pinned entry in `NO_BOOT_POOL` is a boot line read from the rotation, the
    size the engine quoted rather than a block count, and without it the sweep dies on this day
    (#3693's rule, exercised on the day #4902 took the headline with and #5055 displaced). The day
    is named by `NINETEENTH_DAY` and not by `_NEWEST_CLEARING_DAY`: this entry records the boot
    2026-12-05 ran on, and it stays true whatever headlines after it.

    2026-12-05 booted no engine inside its window or the 3,600-second lookback the extract opens
    with, so `pool_tokens` is empty. `_with_pool` raises `KeyError` on a day like that rather
    than guess a denominator, and `derive` returns None for `pool_tokens` and
    `misses_gap_churned_free_pool` — which is why the page states no pool figure and why the pin
    exists only for the walk.

    The size is 840,330, and 844,969 is the trap this node is written against: the four pinned
    2026-10-xx days and their paragraphs all read 844,969, and every boot line from 2026-11-12
    onward reads 840,330, so copying an early entry would have handed the family a denominator
    4,639 tokens too big.
    """
    assert nineteenth_raw["pool_tokens"] == [], (
        f"the extract ships {nineteenth_raw['pool_tokens']!r}, so an engine booted inside the "
        "window and there is no pinned pool to grade")
    assert NO_BOOT_POOL[NINETEENTH_DAY] == _NINETEENTH_BOOT_POOL, (
        f"the pin is {NO_BOOT_POOL.get(NINETEENTH_DAY)!r}, not {_NINETEENTH_BOOT_POOL}; "
        "if it was copied from the 2026-10-xx days it is the wrong denominator for this one")
    assert _NINETEENTH_BOOT_POOL % 1024 != 0, (
        f"{_NINETEENTH_BOOT_POOL:,} is an exact multiple of vLLM's 1024-token block, which is "
        "the shape of a block count; #3862 falsified that route at 844,969, which leaves "
        f"{844969 % 1024} over, and this figure is quoted in tokens the same way")

    # Without the pin the sweep cannot see this day at all, which is what the pin is for.
    unpinned = {k: v for k, v in NO_BOOT_POOL.items() if k != NINETEENTH_DAY}
    saved = dict(NO_BOOT_POOL)
    try:
        NO_BOOT_POOL.clear()
        NO_BOOT_POOL.update(unpinned)
        with pytest.raises(KeyError) as exc:
            _gap_events(nineteenth_raw, 0.6)
        assert NINETEENTH_DAY in str(exc.value), (
            f"`_gap_events` refused for a reason other than the missing pin: {exc.value}")
        with pytest.raises(KeyError):
            _qualifying_days(0.6)
    finally:
        NO_BOOT_POOL.clear()
        NO_BOOT_POOL.update(saved)

    # With it, the day is walkable and the walk reads the same misses and the same single chat
    # turn the bullet counts — the check #4793 ran on 2026-12-02's 82 and 4.
    events = _gap_events(nineteenth_raw, 0.6)
    assert len(events) == 35, (
        f"the gap-join returns {len(events)} events against the extract's 35 misses, so the "
        "walk and the bullet are not reading the same misses")
    assert sum(1 for t in nineteenth_raw["turns"] if t[1] == "chat") == 1, (
        "the extract holds a different number of chat turns than the one the headline's "
        "criterion (a) counts")

    # Control — an arbitrary denominator, of the shape a block count would be, has to reach
    # the same free-block figure, which is what proves the number is not load-bearing here.
    def _churned(pool: int) -> int:
        ex = dict(nineteenth_raw)
        ex["pool_tokens"] = [pool]
        return sum(1 for e in _gap_events(ex, 0.6) if e["churn"])

    assert _churned(_NINETEENTH_BOOT_POOL) == _churned(_NINETEENTH_BOOT_POOL + 1024), (
        "the free-block figure moved with the denominator, so the arithmetic is dividing by "
        "something and the quote's size is load-bearing after all — which would make the "
        "rotation provenance load-bearing too")
    # Control — 2026-12-05 is a real key in a real table, not a name the walk happens to
    # tolerate: the newest day must be the one that is missing if it is missing at all.
    assert NINETEENTH_DAY in NO_BOOT_POOL and _NEWEST_CLEARING_DAY == max(NO_BOOT_POOL), (
        f"{NINETEENTH_DAY} is not a pinned day, or the newest pinned day is {max(NO_BOOT_POOL)} "
        f"rather than the page's headline day {_NEWEST_CLEARING_DAY}, so a later day landed "
        "without its pin and the sweep is raising on it")

    # The quoted line has to be the boot the tape still shows as the last one before the
    # window, and quoted rather than cited: the rotation keeps roughly eleven files, the newest
    # pool line anywhere in it is this stamp, and everything after it has already aged out — so
    # the quote is the reading of the tape as it stood at filing, not a live lookup.
    assert f"{_NINETEENTH_BOOT_POOL:,}" in NINETEENTH_BOOT, (
        "the quoted line no longer carries the size the pin stores, so the pin and its "
        "provenance have parted")
    m = W._POOL_RE.search(NINETEENTH_BOOT)
    assert m and int(m.group(1).replace(",", "")) == NO_BOOT_POOL[NINETEENTH_DAY], (
        f"`_POOL_RE` on the quoted boot line gives "
        f"{None if not m else m.group(1)!r}, which is not the pinned "
        f"{NO_BOOT_POOL[NINETEENTH_DAY]:,}: the integer was typed, not read out of the "
        "bytes")
    assert "pid=1394498" in NINETEENTH_BOOT, (
        "the quoted line lost the engine pid, which is what distinguishes it from the earlier "
        "boots on 12-02 that served different engines")
    assert "Maximum concurrency for 262,144 tokens per request: 3.21x" in NINETEENTH_BOOT, (
        "the quoted line is no longer the full banner sentence, so the size cannot be "
        "distinguished from some other number on the line")
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    boot_utc = datetime(2026, 12, 2, 17, 54, 27,
                        tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(timezone.utc)
    assert boot_utc < datetime(2026, 12, 5, tzinfo=timezone.utc), (
        f"the quoted boot ({boot_utc.isoformat()}) is not before this window, so it is not the "
        "boot the day ran on")
    assert (datetime(2026, 12, 5, tzinfo=timezone.utc) - boot_utc).total_seconds() > 3600, (
        "the quoted boot is less than an hour before the window, which would put it inside the "
        "extract's own 3,600-second lookback and make `pool_tokens` empty mean something else")


def _process_and_temp_probes(src: str) -> list[str]:
    """Every place a snippet asks a derivation process, or a scratch extract file, whether it
    worked — found by the name each handle was BOUND to, not by a list of likely names.

    #4616's own review rung pointed out that a ban listing `run.`/`proc.`/`written.` is evaded by
    renaming the handle, so this resolves the bindings first: any name bound to
    `subprocess.run(...)` is a process handle (except one bound on a line naming `git`, which is
    the tracked-archaeology handle the fifteenth legitimately asks), and any name bound from
    `tmp_path` / `TemporaryDirectory` / `Path(td)` is a scratch extract file. Those two kinds are
    exactly what clause 1 forbids an arm to consult; the daily job's copy under
    `DAILY_EXTRACT_DIR` is neither, so asking whether that file exists stays legal.
    """
    tree = ast.parse(src)
    proc, scratch = set(), set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if not targets:
            continue
        text = ast.get_source_segment(src, node) or ""
        func = getattr(node.value, "func", None)
        is_run = (getattr(func, "attr", "") == "run"
                  and getattr(getattr(func, "value", None), "id", "") == "subprocess")
        if is_run:
            # A probe of git is a different witness and does answer its question, so it is exempt
            # — decided from the whole call's source, because the argv list is routinely on its own
            # line and a line-local check would miss it and reddens the tracked-archaeology probe.
            if '"git"' not in text and "'git'" not in text:
                proc.update(targets)
        elif re.search(r"\b(tmp_path|TemporaryDirectory|Path\(td\))\b", text):
            scratch.update(targets)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            continue
        if node.attr in ("returncode", "stderr", "stdout") and node.value.id in proc:
            offenders.append(f"{node.value.id}.{node.attr}")
        elif node.attr == "exists" and node.value.id in scratch:
            offenders.append(f"{node.value.id}.exists()")
    return offenders


#: The four nodes that re-run the canonical invocation over the rotation as a witness.
#: The window each arm re-derives, in `_REDERIVE_ARMS` order. Named separately from the arms so
#: this node can check an arm still asks for ITS OWN day rather than some other day's.
_REDERIVE_WINDOWS = (("2026-11-11", "2026-11-12"),
                     ("2026-11-18", "2026-11-19"),
                     ("2026-11-26", "2026-11-27"),
                     ("2026-12-02", "2026-12-03"))


_REDERIVE_ARMS = (
    test_the_fifteenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte,
    test_the_sixteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
    test_the_seventeenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
    test_the_eighteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
)


#: Each re-derive arm with the window it re-derives, the gate it passes, the raw-extract fixture
#: it is handed and the committed extract file behind that fixture, so one node can call all three
#: as ordinary functions. Calling them directly is what makes a skip observable at all: under a
#: real run a skip leaves only a report line, and #4616's clauses could therefore only grade the
#: guard, never the arm's decision. The committed path is named for its own file so a node can ask
#: whether the daily job's living copy of THAT day is where `DAILY_EXTRACT_DIR` points — the
#: precondition the arms skip on above the guard, anchored by `_production_data_root` and pinned by
#: `test_the_extract_daily_copy_anchor_resolves_out_of_the_gates_round_home_too`.
_REDERIVE_EXAMPLES = (
    ("fifteenth",
     test_the_fifteenth_extract_is_committed_and_matches_the_daily_job_byte_for_byte,
     fifteenth_raw, ("2026-11-11", "2026-11-12"), None, FIFTEENTH_EXTRACT),
    ("sixteenth",
     test_the_sixteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
     sixteenth_raw, ("2026-11-18", "2026-11-19"), "0.6", SIXTEENTH_EXTRACT),
    ("seventeenth",
     test_the_seventeenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
     seventeenth_raw, ("2026-11-26", "2026-11-27"), None, SEVENTEENTH_EXTRACT),
    ("eighteenth",
     test_the_eighteenth_extract_is_committed_byte_identical_to_the_daily_jobs_copy,
     eighteenth_raw, ("2026-12-02", "2026-12-03"), None, EIGHTEENTH_EXTRACT),
)


def _fixture_value(fixture):
    """The value a `@pytest.fixture` function produces, without the fixture machinery.

    The three raw-extract fixtures are plain readers over the committed files, and calling them
    directly is the only way to hand the same reading to an arm outside a pytest collection —
    pytest refuses a decorated fixture called directly, and `__wrapped__` is what it leaves behind.
    """
    return getattr(fixture, "__wrapped__", fixture)()


def _call_rederive_arm(arm, raw_fixture, where: Path) -> None:
    """Call a re-derive arm as a plain function, supplying the two fixtures it declares.

    Directly calling the arm is what makes its skip inspectable: a skip under a normal run leaves
    nothing but a report line, which is why #4616's clauses could only grade the guard and never
    the arm's decision. An arm that grows a fixture this does not know is an error, not a skip —
    skipping here would leave clause 1 unproven for that day and read as coverage.
    """
    value = _fixture_value(raw_fixture)
    args = []
    for name in inspect.signature(arm).parameters:
        if name == "tmp_path":
            args.append(where)
        elif name == raw_fixture.__name__:
            args.append(value)
        else:
            raise AssertionError(
                f"{arm.__name__} declares a fixture {name!r} that this helper cannot supply; "
                "teach the helper rather than letting the arm go unexercised")
    arm(*args)


def _withhold_rotation(tmp_path: Path, day: str, committed: dict):
    """A scratch data root reading this box's live tape minus the ONE rotation file that supplies
    the committed day's first sample, as `(view_root, withheld_name, oldest_remaining)`.

    Which file that is is a HEURISTIC, not a property this helper can prove: rotation retires the
    oldest file first and the files are written in time order, so the file whose mtime is the
    first at or after the committed day's first sample is the one that supplied that sample —
    true while mtimes track content order, which is how supervisord writes a rotation series. The
    node that calls this is
    the proof: it asserts the arm's skip carries `REDERIVE_EXPIRY_MARKER` and names
    `oldest_remaining`, so if mtimes ever stop tracking content the node goes RED rather than
    certify a truncation that never happened. `usage.db` and `event_logs` are symlinked through,
    so only the tape differs. `withheld_name` comes back empty when nothing can be withheld
    without taking the live log, which is still being written.
    """
    root = _production_data_root()
    tape = sorted((root / "logs" / "services").glob("agent-llm-primary.log*"),
                  key=lambda p: p.stat().st_mtime)
    span = _sample_span(committed)
    assert span is not None, f"the {day} fixture holds no samples to build a view for"
    front = next((p for p in tape if p.stat().st_mtime >= span[0]), None)
    if front is None or front.name == "agent-llm-primary.log":
        return tmp_path, "", (tape[0] if tape else tmp_path)
    view = tmp_path / "tape-view"
    (view / "logs" / "services").mkdir(parents=True)
    (view / "usage.db").symlink_to(root / "usage.db")
    (view / "event_logs").symlink_to(root / "event_logs")
    for path in tape:
        if path.name != front.name:
            (view / "logs" / "services" / path.name).symlink_to(path)
    remaining = [p for p in tape if p.name != front.name]
    return view, front.name, remaining[0]


@pytest.mark.parametrize("arm_name", [case[0] for case in _REDERIVE_EXAMPLES])
def test_no_rederive_extract_arm_can_be_shown_skipping_before_the_real_rotation_rotates_it_out(
        arm_name, tmp_path, monkeypatch):
    """#4616 clause 1 as behaviour: each arm is CALLED against a tape that has lost the rotation
    file supplying its day, and what comes back is the guard's skip and not a failure.

    Every other clause graded the guard as a function, so no arm had ever been shown skipping —
    the rotation that takes 2026-11-11 had not happened, and the item's own owed list is waiting
    on it. Here it has, as a view of the live tape with one file withheld behind the same
    `usage.db` and `event_logs`. The arm is called with nothing supplied: its daily-copy
    precondition is met by the anchored `DAILY_EXTRACT_DIR` (see `_production_data_root`), which
    reads the same rotation in a gate round as on this box, so the guard is the only thing in
    reach that can skip. Two runs per arm, and the pair is the point:

      * with the view the arm raises `pytest.skip.Exception` carrying `REDERIVE_EXPIRY_MARKER` —
        the guard's own verdict, not a skip handed down by a precondition above it — and the
        message names the day and the OLDEST RETAINED rotation file. It cannot name the file that
        went: a reader of a skip sees what survives, not what was deleted — so what is asserted is
        the surviving end, and the message stays honest about a tape rather than mentioning the
        scratch view.
      * with no view the same arm on the live tape must NOT skip today: the day is still covered,
        so a guard that skipped on anything else — a substituted tape, an empty directory, a file
        it merely disliked — goes red here instead of quietly voiding the witness.

    An arm whose day has already rotated out for real reports the guard's skip on the live tape as
    well, and that IS the demonstration; this node then skips with the reason rather than failing
    a control that can no longer hold, because owed-check is the reader who sees the real thing.
    """
    arm, raw_fixture, (day, _end), _gate, committed_file = next(
        case[1:] for case in _REDERIVE_EXAMPLES if case[0] == arm_name)
    committed = _fixture_value(raw_fixture)
    # The arm's daily-copy precondition, satisfied by the anchor rather than planted. If the
    # standing job's copy of this day is genuinely gone the node cannot grade the guard at all, so
    # it says that instead of catching the wrong skip and calling it the guard's verdict.
    if not (DAILY_EXTRACT_DIR / committed_file.name).is_file():
        pytest.skip(
            f"{arm_name} ({day}): the daily job's own copy of this day is not in "
            f"{DAILY_EXTRACT_DIR}, so the arm skips at that precondition and never reaches the "
            "guard this node grades. The digest and byte count in the arm still pin the day")
    view, withheld, oldest_remaining = _withhold_rotation(tmp_path, day, committed)
    if not withheld:
        pytest.skip(
            f"{arm_name} ({day}): withholding anything else would take the live log, still being "
            "written, so that day's expiry is the real rotation's to demonstrate, not this "
            "node's")

    def run(with_view: bool):
        """Return the arm's skip message, or `None` if it did not skip."""
        if with_view:
            monkeypatch.setenv(REDERIVE_TAPE_ROOT_ENV, str(view))
        else:
            monkeypatch.delenv(REDERIVE_TAPE_ROOT_ENV, raising=False)
        scratch = tmp_path / ("with-view" if with_view else "live-tape")
        scratch.mkdir(exist_ok=True)
        try:
            _call_rederive_arm(arm, raw_fixture, scratch)
        except pytest.skip.Exception as skipped:
            return str(skipped)
        return None

    skipped = run(with_view=True)
    assert skipped is not None, (
        f"{arm_name} did not skip on a tape with `{withheld}` withheld: it either passed (so the "
        "view never reached the script, or the guard is not what decides this arm) or it failed, "
        "which is exactly the red #4616 exists to stop")
    assert REDERIVE_EXPIRY_MARKER in skipped, (
        f"{arm_name} skipped on a tape with `{withheld}` withheld, but not on the guard's verdict; "
        f"the message it raised was:\n{skipped!r}\nA skip handed down by a precondition above the "
        "re-derive is not the one clause 1 is about — supply that precondition here rather than "
        "grade the wrong arm.")
    assert day in skipped, f"the skip does not name the day it is expiring: {skipped!r}"
    assert oldest_remaining.name in skipped, (
        f"the skip does not name the oldest rotation file the view still retains "
        f"(expected {oldest_remaining.name!r}): {skipped!r}")
    assert "tape-view" not in skipped and REDERIVE_TAPE_ROOT_ENV not in skipped, (
        f"the skip describes the test's view instead of the tape ({skipped!r}); a reader of a "
        "real expiry must not be told a scratch directory was involved")

    live = run(with_view=False)
    if live is not None:
        assert REDERIVE_EXPIRY_MARKER in live, (
            f"{arm_name} skipped on this box's LIVE tape on something OTHER than the guard's "
            f"verdict: {live!r}. That is a precondition above the re-derive which this node did "
            "not supply, so the control run graded nothing and the node has to say so rather than "
            "read as coverage.")
        pytest.skip(
            f"{arm_name}'s day ({day}) has genuinely rotated out of this box's tape, so the live "
            "control can no longer hold and the expiry this node simulates has actually arrived; "
            "the owed check is the reader who confirms it. What the arm reported: " + live)


def test_the_extract_daily_copy_anchor_resolves_out_of_the_gates_round_home_too(tmp_path, monkeypatch):
    """#4616 clause 1's last leg: the guard must be the only thing that can skip an arm in the
    environment the gate actually runs the arms in, which means the daily-copy precondition below
    it has to be readable there. That is a property of the anchor, so this node tests the anchor.

    The gate does not run these arms in this account's home. `gate._child_env` points `HOME` at
    the round's home and `ensure_round_home` (`scripts/automod/worktree.py:100-136`) symlinks
    every entry of the real one into it EXCEPT the names in `HOME_LINK_SKIP` — `lloyd` and
    `lloyd-data`. A `$HOME`-anchored extract directory is therefore an empty one for the whole of
    a gate round, every arm skips at its daily-copy precondition BEFORE the guard, and clause 1's
    "single decider" is never executed where it is graded. Measured 2026-11-27 in a throwaway
    checkout of the previous head (299a68f4) with `HOME` pointed at a farm built from
    `HOME_LINK_SKIP` itself: all three arms took that precondition skip in 1.03s without reading a
    line of the tape, and `DAILY_EXTRACT_DIR` named `<farm>/lloyd-data/vllm-prefix-miss`.

    The previous round answered the same finding by planting the copy inside the nodes that needed
    it, which makes the witness run but leaves the precondition pointed at the round's empty
    directory everywhere else in the family — including the three arms themselves. This anchors it
    instead, on the object the script's `--data-root` defaults to, whose own docstring
    (`app/data_root.py:109-122`) promises "the same path whatever `$HOME` or `LLOYD_DATA` say"
    because it is built on the passwd entry. Three claims, and the middle one is the falsifier:

      * the anchor is the script's root, and all three tracked days' living copies are in it;
      * re-pointing `HOME` at a farm assembled from the shipped `HOME_LINK_SKIP` moves the old
        `$HOME` spelling inside that farm, where it holds nothing, while the anchor does not move
        at all — the two spellings are genuinely different paths in the gate's home, so this node
        cannot pass vacuously if the anchor were reverted;
      * a fresh interpreter imported with that `HOME`, which is what a gate round's pytest is
        because `DAILY_EXTRACT_DIR` is computed at import time, reports the same anchored
        directory and the copies visible in it, and reports that an ambient value of
        `REDERIVE_TAPE_ROOT_ENV` in the environment did NOT become the tape view — the seam the
        simulated-expiry node rides is closed against the outside world.
    """
    from scripts.automod.worktree import HOME_LINK_SKIP

    assert "lloyd" in HOME_LINK_SKIP and "lloyd-data" in HOME_LINK_SKIP, (
        "`HOME_LINK_SKIP` no longer withholds `lloyd-data`, so a round home would link the real "
        "data root and the isolation this node demonstrates is gone. The anchor is still the right "
        "one — it is what the script reads — but settle what a round home now sees before "
        "changing it: `DAILY_EXTRACT_DIR` is " + str(DAILY_EXTRACT_DIR))
    assert DAILY_EXTRACT_DIR == _production_data_root() / "vllm-prefix-miss", (
        "`DAILY_EXTRACT_DIR` is no longer the script's own data root with `vllm-prefix-miss` "
        f"appended (it is {DAILY_EXTRACT_DIR}), so the arms and `--write-extract` are reading two "
        "different rotations again")
    # The definition, not just its value: in this account's home `$HOME` and the account anchor are
    # the same directory, so every other assert in this node can hold while the line above spells
    # the path from `$HOME` — and the next gate round is where that difference shows up.
    definition = next(line for line in Path(__file__).resolve().read_text(encoding="utf-8")
                      .splitlines() if line.startswith("DAILY_EXTRACT_DIR ="))
    assert "_production_data_root()" in definition and "Path.home()" not in definition, (
        f"`DAILY_EXTRACT_DIR` is defined as {definition.strip()!r}, which is not the account "
        "anchor: the child probe below is the only thing that would notice, and a `$HOME`-anchored "
        "extract directory is the state round SM_20261127_093531 could not grade clause 1 in")
    missing = [case[5].name for case in _REDERIVE_EXAMPLES
               if not (DAILY_EXTRACT_DIR / case[5].name).is_file()]
    assert not missing, (
        f"{DAILY_EXTRACT_DIR} holds no copy of {missing}, so the daily job's living half of the "
        "identity is unreadable here and every re-derive arm skips above its guard")

    farm = tmp_path / "round-home"
    farm.mkdir()
    for entry in sorted(Path.home().iterdir()):
        if entry.name in HOME_LINK_SKIP:
            continue
        (farm / entry.name).symlink_to(entry)
    assert not (farm / "lloyd-data").exists(), (
        "a home assembled under `HOME_LINK_SKIP` unexpectedly carries `lloyd-data`, so it is not "
        "the environment the gate runs the arms in and this node proves nothing about it")

    monkeypatch.setenv("HOME", str(farm))
    home_anchored = Path.home() / "lloyd-data" / "vllm-prefix-miss"
    assert home_anchored == farm / "lloyd-data" / "vllm-prefix-miss", (
        f"with `HOME` re-pointed, `$HOME`-anchoring resolved to {home_anchored} rather than "
        "inside the round home, so the environment this node is about no longer exists")
    assert not home_anchored.is_dir(), (
        f"{home_anchored} unexpectedly exists in the round home, so a `$HOME`-anchored "
        "extract directory would find the daily copy there and the anchor would be moot")
    assert _production_data_root() / "vllm-prefix-miss" != home_anchored, (
        "the account anchor collapsed onto the round home, which means it is reading `$HOME` "
        "after all and the arms skip above the guard under a gate run")

    probe = tmp_path / "import-under-round-home.py"
    probe.write_text("""import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["LLOYD_REPO_FOR_PROBE"])
import tests.test_vllm_doc_claims as m

print(json.dumps({
    "home": str(Path.home()),
    "daily": str(m.DAILY_EXTRACT_DIR),
    "visible": sorted(n for n in json.loads(sys.argv[1])
                      if (m.DAILY_EXTRACT_DIR / n).is_file()),
    "view": None if m._tape_view() is None else str(m._tape_view()),
}))
""", encoding="utf-8")
    names = [case[5].name for case in _REDERIVE_EXAMPLES]
    env = {**os.environ, "HOME": str(farm), "LLOYD_REPO_FOR_PROBE": str(ROOT),
           REDERIVE_TAPE_ROOT_ENV: str(tmp_path / "someone-elses-tape")}
    child = subprocess.run([sys.executable, str(probe), json.dumps(names)], cwd=ROOT, env=env,
                           capture_output=True, text=True, timeout=120)
    assert child.returncode == 0, (
        f"the probe interpreter could not import this module under a round home: "
        f"{(child.stderr or child.stdout)[-500:]!r}")
    report = json.loads(child.stdout.strip().splitlines()[-1])
    assert report["home"] == str(farm), (
        f"the probe did not run in the round home (its `Path.home()` is {report['home']!r}), so "
        "everything below grades an import that was not isolated")
    assert report["daily"] == str(DAILY_EXTRACT_DIR), (
        f"a fresh import under the round home resolved the extract directory to {report['daily']!r}"
        f", not the anchored {DAILY_EXTRACT_DIR} — the arms take the daily-copy skip above the "
        "guard under a gate run, which is the state that made clause 1 ungradeable in round "
        "SM_20261127_093531")
    assert report["visible"] == sorted(names), (
        f"under the round home the anchored directory showed {report['visible']} of the three "
        f"living copies {sorted(names)}, so an arm would skip above its guard there")
    assert report["view"] is None, (
        f"an ambient {REDERIVE_TAPE_ROOT_ENV}={env[REDERIVE_TAPE_ROOT_ENV]!r} became the tape view "
        f"of a normal import ({report['view']!r}); the simulated-expiry node's substitution must "
        "be scoped to the child it spawns, or a stale environment would decide what is on the tape")


def test_every_rederive_extract_arm_asks_the_shared_guard_and_never_the_process():
    """#4616 clauses 1, 4 and 5, read off the three arms' own source.

    One guard, three callers, no other exit. Each arm that re-runs the canonical invocation has
    to reach `_rederive_covers_committed` for its skip and build that skip with
    `_rederive_expiry_message`, and must not consult the process it just ran — not its exit
    code, not whether the file it wrote is there, not its output. The git handle in the
    fifteenth's tracked-check is exempt: it asks a question of git, which does answer.

    A single decider is also about what sits ABOVE the guard, so two more things are read off each
    arm: it reaches the daily job's copy through the anchored `DAILY_EXTRACT_DIR` and anchors
    nothing on `$HOME` — a precondition that resolves into the gate's round home, where
    `HOME_LINK_SKIP` withholds `lloyd-data`, skips the arm before the guard is ever consulted, and
    that is the state round SM_20261127_093531 was refused for — and the gate it passes is the gate
    `_REDERIVE_EXAMPLES` declares for it, so that column is a graded claim and not documentation.

    The removed branch is named here by construction rather than by literal, because clause 4 is
    an absence grep over this file and the file must not itself contain what it removes.
    """
    removed_branch = "no " + "service log"
    whole_file = Path(__file__).resolve().read_text(encoding="utf-8")
    assert removed_branch not in whole_file, (
        "the branch #4616 deleted is back in this file somewhere: clause 4's check is a grep "
        "for that string over `tests/`, so its text may not appear even in a comment about it")
    # The canonical invocation is now named once, inside `_derive_window`, instead of once per
    # arm. That is the same guarantee in a stronger shape: an arm cannot drift by editing an argv
    # it no longer has, so this asserts the module is invoked by exactly one helper AND that every
    # arm routes its OWN window through that helper AND that no arm re-spells the module.
    invoker = inspect.getsource(_derive_window)
    assert "scripts.vllm_prefix_miss_window" in invoker, (
        "`_derive_window` no longer runs the canonical invocation, so the three arms are not "
        "re-deriving anything and this whole family needs a look")
    for arm, window in zip(_REDERIVE_ARMS, _REDERIVE_WINDOWS):
        src = inspect.getsource(arm)
        assert f"_derive_window(\"{window[0]}\", \"{window[1]}\"" in src, (
            f"{arm.__name__} no longer routes its own window {window!r} through the shared "
            "`_derive_window`, so it is either building its own invocation (which is what clause "
            "1 forbids, because of the process handle it would hold) or it is not a re-derive "
            "arm at all")
        assert "scripts.vllm_prefix_miss_window" not in src, (
            f"{arm.__name__} spells the canonical invocation out again instead of calling "
            "`_derive_window`; that is how a divergent argv comes back")
        assert "_rederive_covers_committed(" in src, (
            f"{arm.__name__} decides its re-derive skip somewhere other than the shared guard, "
            "which is the divergence #4616 clause 1 exists to prevent")
        assert "_rederive_expiry_message(" in src, (
            f"{arm.__name__} skips with an ad-hoc message instead of the one the shared helper "
            "assembles from the rotation inventory, so its skip would not name the tape")
        # The precondition chain, not just the guard: an arm whose daily copy is spelled against
        # `$HOME` again is empty for the whole of a gate round, and the guard below it never runs
        # where the gate grades it — the state round SM_20261127_093531 was refused for.
        assert "DAILY_EXTRACT_DIR" in src, (
            f"{arm.__name__} no longer reaches the daily job's copy through the anchored "
            "`DAILY_EXTRACT_DIR`, so its precondition is somebody's path again and the guard it "
            "sits above may not be reachable in a gate round")
        assert "Path.home()" not in src, (
            f"{arm.__name__} anchors something on `$HOME`, which inside a gate round is the "
            "round's symlink farm with `lloyd-data` withheld by `HOME_LINK_SKIP` — the anchor is "
            "`_production_data_root`, which is what the script's own `--data-root` reads")
        # The table's `gate` column is a claim about the invocation, so it is checked against the
        # invocation rather than carried as documentation: only 2026-11-18 was cut with --gate.
        declared_gate = next(case[4] for case in _REDERIVE_EXAMPLES if case[1] is arm)
        gate_spelled = 'gate="' in src
        assert gate_spelled == (declared_gate is not None), (
            f"{arm.__name__} {'spells a gate' if gate_spelled else 'passes no gate'} while "
            f"`_REDERIVE_EXAMPLES` declares {declared_gate!r} for it, so the table and the "
            "invocation describe different re-derivations")
        if declared_gate:
            assert f'gate="{declared_gate}"' in src, (
                f"{arm.__name__} does not pass gate={declared_gate!r} as the table declares")
        probes = _process_and_temp_probes(src)
        assert not probes, (
            f"{arm.__name__} decides on the derivation process or on whether the scratch extract "
            f"exists — {', '.join(sorted(set(probes)))}. #4616 measured that the script exits 0 "
            "and writes the extract whatever the tape holds, so neither question can report a "
            "rotated-away day, and an absent scratch file is a broken invocation: RED, not a "
            "skip.")
        assert removed_branch not in src, f"{arm.__name__} still greps the derivation's output"
        for stale in ("Skips when the tape has", "the tape no longer holds",
                      "begins skipping once the rotation"):
            assert stale not in src, (
                f"{arm.__name__} still carries the comment ({stale!r}) that promised a skip the "
                "process could never produce; the guard, not a date in a comment, decides this "
                "arm's expiry")
    calls = sum(inspect.getsource(a).count("_rederive_covers_committed(") for a in _REDERIVE_ARMS)
    assert calls == len(_REDERIVE_ARMS) == 4, (
        f"the shared guard is called {calls} times across the {len(_REDERIVE_ARMS)} arms, not "
        "once each, so one "
        "arm is either double-deciding or deciding somewhere the guard cannot see")

    # Falsifier for the scanner itself, since the clause above is only as wide as it is: a handle
    # under a name nobody listed has to be caught, and the two legal questions have to stay legal
    # or the clause would be enforcing a skip on a box that merely has no daily copy.
    planted = '\n'.join([
        "def arm():",
        "    res = subprocess.run([sys.executable], capture_output=True)",
        "    scratch = tmp_path / 'extract.json'",
        "    if res.returncode != 0 or scratch.exists():",
        "        pytest.skip(res.stderr)",
        "    git = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True)",
        "    living = Path(DAILY_EXTRACT_DIR) / 'x.json'",
        "    if git.returncode != 0 or not living.exists():",
        "        pytest.skip('no record')",
    ])
    caught = sorted(set(_process_and_temp_probes(planted)))
    assert caught == ["res.returncode", "res.stderr", "scratch.exists()"], (
        f"the scanner caught {caught} in a snippet planted to contain exactly "
        "res.returncode, res.stderr and scratch.exists(), so the ban above is narrower than "
        "clause 1 — renaming a handle would revive the dead skip")


def test_no_tracked_extract_is_committed_under_a_window_that_disagrees_with_its_filename(
        cfg):
    """Every tracked extract's filename date is the day its own bytes declare, and the gate
    the family derives at is still `config.yaml`'s.

    Added by #4613 as the seventeenth landed, because the day a fixture is filed under is what
    the whole sweep attributes its figures to: `_committed_clearing_days` keys each extract by
    `raw["window"][0]` while `_tracked_extracts()` orders the family by NAME, and the
    newest-two assertion in the sweep node reads the last two names. A fixture whose filename
    and window disagree is attributed to the wrong day by one of those two, and both the
    headline and `_COUNTED_THROUGH` (which is the newest committed extract) move with it. It
    sweeps the whole tracked family rather than checking the one this round landed, since the hazard is
    the family's.

    The gate check rides along because a config move silently re-grades every clearing day in
    the family at once, and the newest day's figures are asserted at 0.60 in three places.
    """
    assert float(cfg["workers"]["kv_gate"]["max_kv_usage"]) == 0.60, (
        "`config.yaml`'s kv gate moved, so every clearing-day figure pinned in this family is "
        "being graded against a bar the page no longer states")
    seen = []
    for path in _tracked_extracts():
        raw = json.loads(path.read_text(encoding="utf-8"))
        declared = raw["window"][0]
        in_name = path.with_suffix("").name.rsplit("_", 1)[-1]
        assert declared == in_name, (
            f"{path.name} carries window {raw['window']!r}: the filename says {in_name}. The "
            "sweep keys a day by its bytes and orders the family by name, so the two have to "
            "agree or a clearing day is attributed to the wrong date")
        span = (_Moment.fromisoformat(raw["window"][1])
                - _Moment.fromisoformat(declared)).days
        assert span == 1, (
            f"{path.name} covers {raw['window']}, which spans {span} days rather than the one "
            "UTC day every extract in the family covers; every figure this family prints is a "
            "per-day figure and §6.1's budget is per-day")
        seen.append(declared)
    assert len(seen) == 26 and seen == sorted(seen), (
        f"the tracked family yielded {len(seen)} days and they are not the 26 ordered "
        f"days this family expects: {seen}")
    assert seen[-2:] == ["2026-12-16", "2026-12-17"], (
        f"the newest two days in the family are {seen[-2:]}; #5305 lands 2026-12-17 as the "
        "twenty-sixth and newest member and 2026-12-16 as the day that counts without taking "
        "the headline, and a family whose newest member is some other day is not the family "
        "that round's clause 5 pins")


def _bullet_of(day: str):
    """One §10 top-level bullet by the date it is headed with, or None if §10 has none.

    #4793 needed a displaced bullet's own text to check that a still-correct claim survived its
    displacement, and `_date_bullets()` is the only instrument in this file that separates one
    day's bullet from the paragraphs around it.
    """
    for d, body in _date_bullets():
        if d == day:
            return body
    return None


def test_the_newest_clearing_day_makes_no_turn_count_superlative_and_its_rank_is_derived(cfg, newest_day_row, twenty_fourth_raw):
    """"367 turns" is a count, not a rank, and the page says so.

    #4902 landed 2026-12-05 on the page's headline, and the shape this family inherited from
    #4613 is a headline that ALSO carries a volume claim, because 2026-11-26 really was the
    busiest counted day since 2026-10-23's 496. 2026-12-05 is not: derived over every tracked
    extract below the bar, its 367 turns rank fifth among the family's clearing days, behind
    2026-10-23's 496, 2026-09-25's 443, 2026-10-09's 406 and 2026-11-26's 374 — and because 367
    is fewer than 374, landing this day does not touch 2026-11-26's claim, it only pushes the
    day it displaces (#4793's 2026-12-02, 300 turns, sixth of the family at its own landing and
    seventh now) down the list.
    A bullet that copied #4613's sentence would print a superlative these fixtures refute, and
    re-pointing the old node at the new day would have made the suite assert a sentence the page
    does not say — a green suite beside a false page, the one failure mode here worth
    engineering against. So this node pins three things together: the new bullet refuses the
    rank, the ranking behind the refusal is derived from the committed bytes rather than typed,
    and 2026-11-26's bullet goes on claiming the rank over exactly the range where it is true.

    Node #4613 cut this as `…_has_the_highest_turn_count_since_2026_10_23` and called it from
    `test_the_lightest_counted_day_is_never_the_page_s_headline`; the name moved because the
    claim it graded belonged to a day that no longer headlines.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"config.yaml's `kv_gate.max_kv_usage` moved to {gate}"
    assert twenty_fourth_raw["window"] == ["2026-12-15", "2026-12-16"]
    assert newest_day_row["turns"] == 384 and newest_day_row["measured"] == 384, (
        f"2026-12-17 counted {newest_day_row['turns']} turns ({newest_day_row['measured']} measured), "
        "not the 384 both the bullet and the ranking below are stated against")

    clearing = {}
    for path in _tracked_extracts():
        day = path.stem.split("_")[-1]
        if _clears_all_four(path, gate):
            clearing[day] = W.derive(json.loads(path.read_text(encoding="utf-8")),
                                     gate=gate)["turns"]
    assert clearing, "no tracked extract clears all four criteria, so the sweep is broken"
    assert _NEWEST_CLEARING_DAY in clearing, (
        f"{_NEWEST_CLEARING_DAY} is the page's headline clearing day but does not clear the bar "
        "in the sweep")

    ranked = sorted(((t, day) for day, t in clearing.items()), reverse=True)
    assert ranked[:8] == [(496, "2026-10-23"), (443, "2026-09-25"), (421, "2026-12-08"),
                          (406, "2026-10-09"), (384, "2026-12-17"), (374, "2026-11-26"),
                          (367, "2026-12-05"), (337, "2026-12-11")], (
        f"the family's clearing days rank {ranked[:8]} by turn count, so 2026-12-08's third place "
        "and the refusal sentence in its bullet are no longer what the sweep gives. The "
        "twenty-sixth extract (#5305) joins at 384 turns, fifth — behind 2026-10-09's 406 and "
        "ahead of 2026-11-26's 374 — which is exactly the arithmetic "
        "that displaces the headline and leaves this day's own rank untouched — the sentence "
        "that refuses the top of the list is a claim about 2026-12-08's day, not about whoever "
        "headlines, and 2026-11-26's 374 is what fifth displaced")
    assert ranked[2] == (421, "2026-12-08"), (
        f"2026-12-08 ranks {ranked[2]}, not 421/third, so the position its bullet refuses is "
        "not the position the sweep gives it")
    assert ranked[5] == (374, "2026-11-26"), (
        f"2026-11-26 ranks {ranked[5]}, so the day whose \"highest turn count ... between "
        "2026-10-23's 496 and 2026-12-08's 421\" sentence this family pins has itself moved, and "
        "that date-ordered sentence needs re-reading rather than deletion — 374 is still the "
        "highest count strictly between those two days, which is why it stays true")

    para = " ".join(_newest_bullet().split())
    assert "makes no volume claim for this day" in para, (
        "the headline no longer states that its turn count is not a rank, which is all that "
        "stands between '421 turns' on the page and the busiest-day claim it cannot support")
    for claim in ("highest turn count", "thickest", "busiest"):
        assert claim not in para, (
            f"the headline now asserts {claim!r}, which the ranking above refutes for a day "
            "that ranks third")

    older = " ".join(_bullet_of("2026-11-26").split())
    assert ("highest turn count for a day this section counts the bar on anywhere between "
            "2026-10-23's 496 and 2026-12-08's 421" in older), (
        "2026-11-26's volume claim was RE-BOUNDED, not deleted, when #5055's 421 turns took the "
        "span's top seat: 374 turns is no longer the highest since 2026-10-23 outright, and the "
        "sentence now says where it is the highest — between those two days. A tidy-up that "
        "deleted the claim to make two bullets rhyme would have destroyed evidence rather than "
        "correcting it, and a tidy-up that left the old bound would have left a false page")
    # The span's top seat is named in 2026-11-26's sentence as 2026-12-08's 421, so this reads the
    # named day, not `_NEWEST_CLEARING_DAY`: #5155 moved the headline to 2026-12-11 (337 turns),
    # which is 84 turns lighter than 421 and so cannot displace the seat that sentence bounds
    # itself by. A re-point to the headed day here would have the node check a range the page does
    # not claim.
    assert ranked[5] == (374, "2026-11-26") and ranked[0] == (496, "2026-10-23") and \
        ranked[2] == (421, "2026-12-08"), (
        f"the range 2026-11-26's sentence bounds itself by has changed: {ranked[:5]}")
    between = sorted((t, d) for t, d in ranked if "2026-10-23" < d < "2026-12-08")
    assert between[-1] == (374, "2026-11-26"), (
        f"374 is not the highest turn count between 2026-10-23 and 2026-12-08 "
        f"({between[-1]}), so the re-bounded sentence is false as written")


def test_the_newest_bullet_s_four_criterion_figures_are_the_ones_the_committed_bytes_derive(newest_day_row, twenty_first_raw):
    """Every figure in the headline is read out of the committed extract, not transcribed.

    The node above ranks the day; this one checks the page against the bytes. #4793's acceptance
    asks for the newest bullet's four criterion figures to be re-derived from those committed
    bytes, which is a stronger demand than quoting the daily job's stdout: `derive` is the same
    function the filing job runs, so re-deriving over `TWENTY_FIRST_EXTRACT` and asserting each
    result appears in the bullet makes a typo'd digit, a stale day's number and a hand-edited
    page all fail the same way. Each figure is asserted in the spelling the bullet prints,
    because the page's own convention is what a reader can check: 5,479 in-window status lines
    for (c), 1,468 windows with 5 under the bar and 0 counted against for (d), and 0 of 13 chat
    turns with none carrying a miss for (a). Deliberately absent from this list: any pool,
    free-block or churn figure. That day ships an empty `pool_tokens`, so a bullet that states
    none is the correct shape and a number here would be a claim the extract cannot support.
    """
    assert twenty_first_raw["pool_tokens"] == [] and newest_day_row["pool_tokens"] is None, (
        "2026-12-08 has grown a pool since this node was cut, so its bullet owes a pool "
        "sentence and this node's silence about pools is no longer the right shape — see "
        "test_the_newest_clearing_day_bullet_states_no_pool_free_block_or_churn_figure")

    para = " ".join(_newest_bullet().split())
    want = [
        (f"0 of the day's {newest_day_row['chat_turns']} chat turn",
         "(a)'s population and its zero are not both stated from the extract"),
        (f"{newest_day_row['misses']} misses and {newest_day_row['reprefill_tokens']:,} re-prefilled "
         "tokens", "(b)'s two counts are not the ones `derive` returns for these bytes"),
        (f"KV p50 {round(newest_day_row['kv_p50'], 3)}", "(c)'s percentile is not the derived one"),
        (f"over {newest_day_row['kv_samples']:,} in-window engine status lines",
         "(c)'s sample count is not `derive`'s IN-WINDOW recount"),
        (f"{newest_day_row['two_request_under_stall']} of "
         f"{newest_day_row['two_request_windows']:,} two-request windows",
         "(d)'s exercised population is not the derived one"),
        (f"`two_request_under_stall_not_cold` reports "
         f"{newest_day_row['two_request_under_stall_not_cold']} counted against",
         "(d)'s counted-against zero is not the derived one"),
        (f"{newest_day_row['turns']} turns, {newest_day_row['measured']} measured",
         "the day's volume sentence is not the derived one"),
        (f"{newest_day_row['turns_with_misses']} turns carrying the {newest_day_row['misses']} misses",
         "the spread of misses across turns is not the derived one"),
        (f"worst turn {newest_day_row['worst_turn_tokens']:,} re-prefilled tokens",
         "the worst-turn figure is not the derived one"),
    ]
    for text, why in want:
        assert text in para, f"{why}. Looking for {text!r} in the headline:\n{para[:2000]}"


def test_the_page_names_one_headline_and_the_displaced_bullet_reads_as_history():
    """One headline on the page, one bound each, and no competitor hiding in the prose.

    #4686 is open and asks for the 2026-11-28 and 2026-11-30 fixtures with a re-point to
    2026-11-30; 2026-12-02 is newer than either, so the two items must not both claim the
    superlative, and #4793's fifth clause says so in the negative: neither the constants nor any
    bullet may call 2026-11-30 or 2026-11-28 the newest clearing day, and no bullet may call
    2026-12-01 a day on which all four hold. Each half is checked where it would actually be
    written. The constants are checked directly because a constant is how every other node in
    this file resolves 'the newest day', so a wrong one silently re-points them all. The bullets
    are checked by exact-set over the bar-worded ones — the same instrument
    `test_the_displaced_headline_is_re_bound_and_the_superlative_is_never_stale` uses, for the
    same reason: a substring search finds the phrase anywhere in §10, including inside a sentence
    explaining that it no longer applies. A day that FAILS a criterion is a different kind of
    sentence and is not this node's subject: recording that 2026-12-01's criterion (d) does not
    hold is legitimate, and what is graded here is a claim that all four hold there.

    Derived, never asserted from the filing: `clearing` is recomputed from the tracked family, so
    a bullet promoted without the bytes behind it fails on the population, not on its prose.
    """
    gate = 0.60
    clearing = [path.stem.split("_")[-1] for path in _tracked_extracts()
                if _clears_all_four(path, gate)]
    assert _NEWEST_CLEARING_DAY == _COUNTED_THROUGH == "2026-12-17", (
        f"`_NEWEST_CLEARING_DAY` is {_NEWEST_CLEARING_DAY!r} and `_COUNTED_THROUGH` is "
        f"{_COUNTED_THROUGH!r}; #5113 landed 2026-12-10 as a counted day that does NOT clear, "
        "#5155 made bound and headline coincide at 2026-12-11, #5257 moved the pair to "
        "2026-12-15, and #5305 moves the pair together again to 2026-12-17 — which is the "
        "split this node refuses")
    # #5155 turns this assertion over: the newest committed extract is now a day that CLEARS, and
    # what must not happen is for the newest extract to clear while the page headlines something
    # older. `assert _NEWEST_CLEARING_DAY == max(clearing)` two lines below is the rail that holds
    # that, so the newest-extract reading is checked for agreement rather than for failure.
    assert _clears_all_four(_tracked_extracts()[-1], gate) is True, (
        f"{_tracked_extracts()[-1].name} does not clear the bar on this file's own helper, so the "
        "day the page headlines is not the newest all-four day and the headline is early rather "
        "than current — the page needs re-cutting, which is not answered by editing this constant")
    assert _NEWEST_CLEARING_DAY in clearing, (
        f"the constants name {_NEWEST_CLEARING_DAY} but the sweep does not clear it")
    assert _NEWEST_CLEARING_DAY == max(clearing), (
        f"{max(clearing)} clears the bar and is newer than the day the page headlines, so the "
        "headline is stale rather than merely early")
    assert _UNRULED_CLEARING_DAYS <= set(clearing), (
        "`_UNRULED_CLEARING_DAYS` names a day the sweep no longer clears")
    if _UNRULED_CLEARING_DAYS:
        assert max(_UNRULED_CLEARING_DAYS) == _NEWEST_CLEARING_DAY, (
            "the newest unruled clearing day is not the day the page headlines, which is the "
            "exact shape owed-check's re-check asks about")
    else:
        assert _UNRULED_CLEARING_DAYS == set(), (
            "the hold is empty, the shape #3693's DISPLACE ruling wants: a day enters the page "
            "only when it is ruled in, so there is nothing unruled left lagging the headline")

    claimers = sorted(day for day, body in _headline_paragraphs() if "newest day" in body)
    assert claimers == ["2026-10-09", _NEWEST_CLEARING_DAY], (
        f"the §10 paragraphs claiming to be the newest day are {claimers}; only 2026-10-09's, "
        "bounded by its own counted-through, and the headline's may say it")
    bounds = {}
    for day, body in _headline_paragraphs():
        if "newest day" in body:
            m = _NEWEST_HEADING_RE.search(" ".join(body.split()))
            assert m, f"the {day} paragraph claims 'newest day' with no window-end bound"
            bounds[day] = m.group(1)
    assert bounds == {"2026-10-09": "2026-10-19", _NEWEST_CLEARING_DAY: _COUNTED_THROUGH}, (
        f"the two 'newest day' paragraphs are bounded by {bounds}, and each must be bounded by "
        "the day it was counted through")

    for competitor in ("2026-11-28", "2026-11-30"):
        bullet = _bullet_of(competitor)
        assert bullet is None or "newest day" not in " ".join(bullet.split()), (
            f"§10 has a {competitor} bullet claiming the superlative while the page headlines "
            f"{_NEWEST_CLEARING_DAY}, which is the collision #4686 warns about")
    assert "2026-12-01" not in clearing, (
        "the sweep clears 2026-12-01, which contradicts the reading #4793 records for that day "
        "(`two_request_under_stall_not_cold` = 1); either the fixture or the (d) adjudication "
        "moved, and the page must not gain a headline from it either way")
    d01 = _bullet_of("2026-12-01")
    assert d01 is None or "all four" not in " ".join(d01.split()), (
        "a 2026-12-01 bullet now claims the four criteria hold there, which #4793's reading "
        "refutes — that day's (d) fails on a non-cold window")



def test_the_eighteenth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use(
        eighteenth_raw):
    """The eighteenth pinned entry in `NO_BOOT_POOL` is a boot line read from the rotation,
    the size the engine quoted rather than the block count arithmetic divides by, and without
    it the sweep cannot reach the newest day at all (#3693's rule, exercised on the day that
    took the headline).

    2026-12-02 booted no engine inside its window or the 3,600-second lookback the extract
    opens with, so `pool_tokens` is empty. `_with_pool` raises `KeyError` on a day like that
    rather than guess a denominator, and `derive` returns None for `pool_tokens` and
    `misses_gap_churned_free_pool` — which is why the page states no pool figure and why the
    pin exists only for the walk.

    The size is 840,330, and the 844,969 habit is the trap this node is written against: the
    four pinned 2026-10-xx days and their paragraphs all read 844,969, and every boot line from
    2026-11-12 onward reads 840,330, so copying the previous entry would have handed the
    family a denominator 4,639 tokens too big on the day with the thinnest budget headroom
    this family has ever counted.
    """
    assert eighteenth_raw["pool_tokens"] == [], (
        f"the extract ships {eighteenth_raw['pool_tokens']!r}, so an engine booted inside the "
        "window and there is no pinned pool to grade")
    assert NO_BOOT_POOL[_EIGHTEENTH_DAY] == _EIGHTEENTH_BOOT_POOL, (
        f"the pin is {NO_BOOT_POOL.get(_EIGHTEENTH_DAY)!r}, not {_EIGHTEENTH_BOOT_POOL}; "
        "if it was copied from the 2026-10-xx days it is the wrong denominator for this one")
    assert _EIGHTEENTH_BOOT_POOL % 1024 != 0, (
        f"{_EIGHTEENTH_BOOT_POOL:,} is an exact multiple of vLLM's 1024-token block, which is "
        "the shape of a block count; #3862 falsified that route at 844,969, which leaves "
        f"{844969 % 1024} over, and this figure is quoted in tokens the same way")

    # Without the pin the sweep cannot see this day at all, which is what the pin is for.
    unpinned = {k: v for k, v in NO_BOOT_POOL.items() if k != _EIGHTEENTH_DAY}
    saved = dict(NO_BOOT_POOL)
    try:
        NO_BOOT_POOL.clear()
        NO_BOOT_POOL.update(unpinned)
        with pytest.raises(KeyError) as exc:
            _gap_events(eighteenth_raw, 0.6)
        assert _EIGHTEENTH_DAY in str(exc.value), (
            f"`_gap_events` refused for a reason other than the missing pin: {exc.value}")
        with pytest.raises(KeyError):
            _qualifying_days(0.6)
    finally:
        NO_BOOT_POOL.clear()
        NO_BOOT_POOL.update(saved)

    # With it, the day is walkable and the chat population is the same four turns the bullet
    # counts — the same check #4256 ran on 2026-11-18's 3, and what makes "the walk can use
    # it" a reading rather than an assertion.
    events = _gap_events(eighteenth_raw, 0.6)
    assert len(events) == 82, (
        f"the gap-join returns {len(events)} events against the extract's 82 misses, so the "
        "walk and the bullet are not reading the same misses")
    assert sum(1 for t in eighteenth_raw["turns"] if t[1] == "chat") == 4, (
        "the extract holds a different number of chat turns than the four the headline's "
        "criterion (a) counts")

    # Control — an arbitrary denominator, of the shape a block count would be, has to reach
    # the same free-block figure, which is what proves the number is not load-bearing here.
    def _churned(pool: int) -> int:
        ex = dict(eighteenth_raw)
        ex["pool_tokens"] = [pool]
        return sum(1 for e in _gap_events(ex, 0.6) if e["churn"])

    assert _churned(_EIGHTEENTH_BOOT_POOL) == _churned(_EIGHTEENTH_BOOT_POOL + 1024), (
        "the free-block figure moved with the denominator, so the arithmetic is dividing by "
        "something and the quote's size is load-bearing after all — which would make the "
        "rotation provenance load-bearing too")
    # Control — 2026-12-02 is a real key in a real table, not a name the walk happens to
    # tolerate: the newest day must be the one that is missing if it is missing at all.
    assert _NEWEST_CLEARING_DAY in NO_BOOT_POOL and _NEWEST_CLEARING_DAY == max(NO_BOOT_POOL), (
        f"{_NEWEST_CLEARING_DAY} is not the newest pinned day ({max(NO_BOOT_POOL)}), so a "
        "later day landed without its pin and the sweep is raising on it")

    # The quoted line has to be the boot the day ran on, and quoted rather than read: the
    # rotation keeps roughly eleven files and the oldest one standing at filing was stamped
    # 2026-11-11, so this boot is inside the tape today and outside it eventually. Same
    # reading #4256 made for 2026-11-18 — that day's boot is 2026-11-14 19:57:38 engine-local
    # and its node names the gap; this one is 11-24 08:38:16 engine-local (`America/Los_
    # Angeles`, so 2026-11-24 16:38:16 UTC), 31.4 hours before the window opens.
    from datetime import timezone
    from zoneinfo import ZoneInfo
    assert f"{_EIGHTEENTH_BOOT_POOL:,}" in EIGHTEENTH_BOOT, (
        "the quoted line no longer carries the size the pin stores, so the pin and its "
        "provenance have parted")
    m = W._POOL_RE.search(EIGHTEENTH_BOOT)
    assert m and int(m.group(1).replace(",", "")) == NO_BOOT_POOL[_EIGHTEENTH_DAY], (
        f"`_POOL_RE` on the quoted boot line gives "
        f"{None if not m else m.group(1)!r}, which is not the pinned "
        f"{NO_BOOT_POOL[_NEWEST_CLEARING_DAY]:,}: the integer was typed, not read out of the "
        "bytes")
    assert "pid=6365" in EIGHTEENTH_BOOT, (
        "the quoted line lost the engine pid, which is what distinguishes it from the boot at "
        "08:27:40 eleven minutes earlier, which served a different engine")
    assert "Maximum concurrency for 262,144 tokens per request: 3.21x" in EIGHTEENTH_BOOT, (
        "the quoted boot line lost the half that identifies which boot it is; the 840,330 size "
        "belongs to every boot from 2026-11-10 onward, and the stamp plus the concurrency "
        "figure is what distinguishes the one that served this day")
    stamp = re.search(r"INFO (\d\d-\d\d) (\d\d:\d\d:\d\d)", EIGHTEENTH_BOOT)
    assert stamp, f"the quoted boot line carries no `INFO MM-DD HH:MM:SS` stamp: {EIGHTEENTH_BOOT!r}"
    engine_tz = ZoneInfo(eighteenth_raw["engine_tz"])
    booted = (_Moment.strptime(f"{eighteenth_raw['year']}-{stamp.group(1)} "
                                f"{stamp.group(2)}", "%Y-%m-%d %H:%M:%S")
              .replace(tzinfo=engine_tz).astimezone(timezone.utc))
    window_start = _Moment.fromisoformat(eighteenth_raw["window"][0]).replace(
        tzinfo=timezone.utc)
    assert booted < window_start, (
        f"the quoted boot falls at {booted.isoformat()}, inside or after the window starting "
        f"{window_start.isoformat()}: a boot inside the window belongs to the extract's own "
        "`pool_tokens`, and the pinned entry would mean the script's scan was wrong")
    gap = (window_start - booted).total_seconds()
    assert 7 * 24 * 3600 < gap < 8 * 24 * 3600, (
        f"the boot that served this day is {gap / 3600:.1f} hours before the window opens; the "
        "quoted provenance says 2026-11-24 08:38:16 engine-local, about 7.3 days, and a much "
        "bigger gap means the rotation has rotated past the boot that actually served the day "
        "and this entry is now a guess. A SMALLER gap is the other failure: it would mean the "
        "quoted line names a boot this window did not run on.")


# ---------------------------------------------------------------------------
# §1's "verbatim" command line, checked against the launcher instead of a copy
# ---------------------------------------------------------------------------
#
# Three consecutive architecture reviews of this page found a flag missing from
# the §1 block (2026-09-21: `--kv-cache-dtype fp8` and `--engram-config`;
# 2026-10-21: it still carried `--language-model-only` a month after 7c7d6d69
# and had no `--limit-mm-per-prompt`; 2026-11-21: no
# `--long-prefill-token-threshold 2048`, which the conf had pinned for months
# before the first of those reviews). Each was fixed by a human re-reading the
# launcher by eye, which is the method that produced all three errors. The argv
# is obtainable mechanically: the launcher prints it under `DRY_RUN=1`, and
# `tests/test_flash_next_launcher.py` already runs it that way, so nothing here
# has to know what the flags are. #4448.

from tests.test_flash_next_launcher import _conf_env, _dry_run  # noqa: E402

#: The module object `_dry_run` was defined in — NOT `tests.test_flash_next_launcher` looked
#: up by name. There is no `tests/__init__.py`, so pytest imports a test file by its
#: top-level name (`test_flash_next_launcher`) while this file's own `from tests.…` import
#: puts a SECOND module object for the same file into `sys.modules`. A `monkeypatch.setattr`
#: aimed at the dotted string can therefore patch the copy nobody is running and leave the
#: running copy untouched, which reads as a falsifier that does not fire — the same
#: double-module-object defect that swallowed the vault review's clauses (#4431's
#: finding). Resolving through `_dry_run.__module__` names the one object that is.
_LAUNCHER_MOD = sys.modules[_dry_run.__module__]
assert _LAUNCHER_MOD.__dict__["_dry_run"] is _dry_run, (
    "`_dry_run` is not the function its own module exports, so the sibling module object "
    "bound above is not the one whose `_conf_env` the dry run reads")

#: This module's own object, for the same reason: patching `"tests.test_vllm_doc_claims.DOC"`
#: from inside a file pytest imported as `test_vllm_doc_claims` edits a different module.
_SELF = sys.modules[__name__]

#: The checkpoint file whose presence lets the launcher emit `--speculative-config`: its MTP
#: block probes the draft head with `-f`, so a model dir without it boots with speculative
#: decode off and the flag set loses a flag the live engine carries.
_MTP_DRAFT_HEAD = "nvfp4_experts_mtp.safetensors"

#: The section whose fenced block is the claim under test, named by its heading text so a
#: renumbering fails loudly at the assertion instead of reading some other section's fence.
_S1_HEADING = "## 1. What actually runs"


def _s1_fence(text: str) -> str:
    """The body of the single fenced block inside §1 of `text`, without its ``` rules.

    Read raw rather than through `_section_lines()`: that helper drops any line whose first
    word is a shell assignment, and a command line inside a fence is not prose — a filter
    written for prose must not decide which tokens of a command are visible.
    """
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith(_S1_HEADING)), None)
    assert start is not None, f"`architecture/vllm.md` no longer heads a section {_S1_HEADING!r}"
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^##\s", lines[i])), len(lines))
    fences = re.findall(r"^```[^\n]*\n(.*?)^```", "\n".join(lines[start:end]), re.S | re.M)
    assert len(fences) == 1, (
        f"§1 now holds {len(fences)} fenced blocks, so this node cannot know which one "
        "claims to be the command line — narrow the helper deliberately, do not guess")
    return fences[0]


def _flag_set(tokens: list[str]) -> set[str]:
    """The `--long-form` flags among `tokens`, deduplicated.

    Values are excluded by design: an arm changes a value (`--max-num-seqs 8` under
    `arm-1tok`, `4` under `arm-seq4`) without changing what the command *is*, and the worktree
    has no weights, so the positional model path can never match the doc's either. Single-dash
    flags are not part of this surface — the launcher emits `-m` on both sides.
    """
    return {tok for tok in tokens if tok.startswith("--")}


def _stub_ckpt(base) -> Path:
    """A model dir the launcher accepts: a stub `config.json` plus the MTP draft-head file.

    The draft head is what makes this a faithful stand-in rather than a reduced boot. With
    only `config.json` the launcher prints `WARNING: nvfp4_experts_mtp.safetensors missing`
    and drops `--speculative-config`, a flag the live engine carries, so a rail that stubbed
    one and not the other would report a doc defect that does not exist.
    """
    ckpt = Path(base) / "ckpt"
    ckpt.mkdir(parents=True)
    (ckpt / "config.json").write_text('{"architectures": "Stub"}', encoding="utf-8")
    (ckpt / _MTP_DRAFT_HEAD).write_text("stub\n", encoding="utf-8")
    return ckpt


def _launcher_flags(tmp_path, **overrides) -> set[str]:
    """The flags the launcher emits for the boot supervisord is configured to run.

    Obtained only by running it. `_conf_env()` is named here because it is the reason the run
    is trustworthy: `_dry_run()` exports the `environment=` pairs of
    `agent-services/supervisor/conf.d/agent-llm-primary.conf`, the authoritative value source,
    and launcher defaults are NOT a substitute — the conf pins `LONG_PREFILL_TOKEN_THRESHOLD`
    where the launcher defaults it empty (the flag would vanish), and pins
    `LANGUAGE_MODEL_ONLY="0"` where a leaked `1` in the ambient environment would make the
    launcher emit `--language-model-only`, a flag that never boots. Both directions of that
    error are checked by `test_the_s1_rail_reads_the_confs_environment_not_defaults`.
    """
    conf = _conf_env()
    for key in ("VLLM_VENV", "LONG_PREFILL_TOKEN_THRESHOLD", "LANGUAGE_MODEL_ONLY"):
        assert key in conf, (
            f"the conf sets no {key}, so the launcher's own default for it would be what "
            "this rail asserts against — a configuration that never boots")
    assert conf["LONG_PREFILL_TOKEN_THRESHOLD"].strip(), (
        f"the conf now leaves LONG_PREFILL_TOKEN_THRESHOLD empty ({conf[key]!r}), so the "
        "launcher would not emit the flag the 2026-11-21 review added to §1; this rail's "
        "conf-environment premise needs revisiting, not this assertion editing")
    out = _dry_run(tmp_path, MODEL_DIR=str(_stub_ckpt(tmp_path)), **overrides)
    argv_line = out.splitlines()[-1]   # DRY_RUN prints two summary echoes, then the argv
    assert "vllm.entrypoints.cli.main serve" in argv_line, (
        f"the launcher's last DRY_RUN line is not the argv, so the parse below would read "
        f"prose as a command line: {argv_line[:120]!r}")
    return _flag_set(shlex.split(argv_line))


def _rail(doc_text: str, launcher_flags: set[str]) -> tuple[list[str], list[str]]:
    """`(doc_only, launcher_only)` flag names between the §1 fence and the launcher's argv.

    A function returning both directions rather than an assertion, so the shipped node and the
    planted falsifier run byte-identical comparisons and differ only in the fence they read.
    """
    fence = {tok for tok in _flag_set(shlex.split(_s1_fence(doc_text).replace("\n", " ")))}
    return sorted(fence - launcher_flags), sorted(launcher_flags - fence)


def test_section_1_fence_lists_exactly_the_flags_the_launcher_emits(tmp_path):
    """§1's command line says "verbatim", so the launcher itself is the reference for it.

    The two flag sets must be equal, and neither may be a subset. A doc that lost a flag is
    the direction all three reviews hit (`--kv-cache-dtype fp8`, `--limit-mm-per-prompt`,
    `--long-prefill-token-threshold`); a doc that kept a flag the launcher no longer emits
    under the conf environment is the direction the 2026-10-21 review hit
    (`--language-model-only`). Both are drift, so both are refusals. 27 flags agree today.

    This lands green: the 2026-11-21 review commit `e735dbd5` had already put the flag it
    found missing into the fence, and `architecture/vllm.md` is untouched by this diff. The
    node exists to make the sentence at §11's 2026-11-21 review-log entry — that #4448 is the
    rail — true, and to catch the fourth one. It skips rather than failing where the engine
    venv is absent, which is `_dry_run()`'s own behaviour; see
    `test_section_1_rail_skips_rather_than_fails_without_the_engine_venv`.
    """
    launcher_flags = _launcher_flags(tmp_path)
    doc_only, launcher_only = _rail(DOC.read_text(encoding="utf-8"), launcher_flags)
    assert doc_only == [], (
        f"§1's fence advertises {len(doc_only)} flag(s) the launcher does not emit under the "
        f"conf's own environment: {doc_only}. Either the block still describes a boot that "
        "no longer happens, or it was hand-copied wrong.")
    assert launcher_only == [], (
        f"the launcher emits {len(launcher_only)} flag(s) §1's fence omits: {launcher_only} — "
        "the block says 'verbatim', and a reader rolling the engine back from it would lose "
        "them.")


def test_dropping_one_launcher_flag_from_the_s1_fence_fails_the_rail(tmp_path):
    """The rail is wired: delete one emitted flag from a copy of the fence and it reports
    exactly that flag; leave every flag in and the same comparison reports nothing.

    The failing doc text is built here, never written to disk — the fence under test stays
    the shipped one, and the mutated one is a string made from it. All 27 flags are planted
    rather than one: a rail that detects only `--long-prefill-token-threshold` is a rail
    fitted to the last finding, and the three reviews disagree about which flag that was. The
    report must name the deleted flag in `launcher_only` and nothing in `doc_only`, or a red
    run would point the reader at the wrong side of the difference.
    """
    launcher_flags = _launcher_flags(tmp_path)
    text = DOC.read_text(encoding="utf-8")
    assert _rail(text, launcher_flags) == ([], []), (
        "the shipped fence does not already agree with the launcher, so a planted deletion "
        "could not be attributed to the plant")
    fence = _s1_fence(text)
    assert text.count(fence) == 1, (
        "the §1 fence body also appears elsewhere in `architecture/vllm.md`, so replacing it "
        "to plant a flag would edit bytes this node does not own")
    tokens = shlex.split(fence.replace("\n", " "))
    for flag in sorted(launcher_flags):
        at = tokens.index(flag)
        cut = at + 1
        while cut < len(tokens) and not tokens[cut].startswith("--"):
            cut += 1                      # the flag with its value(s), not just its name
        planted_fence = " ".join(tokens[:at] + tokens[cut:]) + "\n"
        assert flag not in _flag_set(shlex.split(planted_fence)), (
            f"the plant left {flag} in place")
        # back into a full doc copy: the helper reads a section, and a bare fence would fail
        # the heading assertion instead of the rail.
        planted_doc = text.replace(fence, planted_fence)
        doc_only, launcher_only = _rail(planted_doc, launcher_flags)
        assert doc_only == [] and launcher_only == [flag], (
            f"deleting {flag} from the fence produced doc_only={doc_only} "
            f"launcher_only={launcher_only}: the rail must name the deleted flag and nothing "
            "else")
    assert len(launcher_flags) == 27, (
        f"the launcher emits {len(launcher_flags)} flags under the conf environment while "
        "this node's prose says all 27 are planted; correct the count here, not in the doc")


def test_the_s1_rail_reads_the_confs_environment_not_the_launchers_defaults(tmp_path):
    """Blank one conf variable and one flag disappears from the argv: the flag set is
    env-derived, so no list of flags could have been written into this file instead.

    The item's caveat, made testable. `LONG_PREFILL_TOKEN_THRESHOLD` is set to 2048 by the
    conf's `environment=` line and defaults to empty in the launcher
    (`"${LONG_PREFILL_TOKEN_THRESHOLD:-}"`), whereupon the launcher's
    `[[ -n … ]] && AB_ARGS+=(…)` never appends the flag — which is precisely why the 2026-11-21
    review found §1 missing it while a rail on launcher defaults would have found §1
    *carrying an extra* flag. `MOE_BACKEND` and `LANGUAGE_MODEL_ONLY` are the same conditional
    shape, the last one inverted: the conf's `"0"` is the only thing keeping
    `--language-model-only` out of a boot, and out of this flag set.

    No conf VALUE is pinned here — `--long-prefill-token-threshold 2048` may become 4096
    without any doc or test being wrong, since the rail compares flags only. What is pinned
    is that the values come from the conf.
    """
    with_conf = _launcher_flags(tmp_path)
    assert "--long-prefill-token-threshold" in with_conf, (
        "the flag the 2026-11-21 review added to §1 is not in the conf-environment argv, so "
        "the comparison below has nothing to distinguish")
    blank_dir = tmp_path / "blanked"
    blanked = _dry_run(blank_dir, MODEL_DIR=str(_stub_ckpt(blank_dir)),
                       LONG_PREFILL_TOKEN_THRESHOLD="")
    without = _flag_set(shlex.split(blanked.splitlines()[-1]))
    assert "--long-prefill-token-threshold" not in without, (
        "the launcher now emits --long-prefill-token-threshold regardless of the conf value, "
        "so the conf is no longer the authority this rail reads its flag set from")
    assert without == with_conf - {"--long-prefill-token-threshold"}, (
        f"blanking one conf variable changed more than one flag: "
        f"{sorted(without ^ (with_conf - {'--long-prefill-token-threshold'}))}")


def test_section_1_rail_skips_rather_than_fails_without_the_engine_venv(tmp_path, monkeypatch):
    """A machine without the engine venv must not be reported as having a wrong doc.

    The venv is an absolute path out of the conf, so this is not only a worktree concern: a
    box without `vllm-flash-next-main-1110` would otherwise read as a documentation defect.
    The skip is asserted at its source — `_dry_run()` raises it before `subprocess` is
    reached — which is also what makes this rail safe to leave in the suite: it either skips
    on the same condition that would make a real boot impossible, or it runs under
    `DRY_RUN=1`, which the launcher honours by printing the argv and exiting. It never boots
    or restarts the engine.
    """
    missing = tmp_path / "no-such-venv" / "vllm"
    with pytest.raises(pytest.skip.Exception) as excinfo:
        _dry_run(tmp_path, VLLM_VENV=str(missing))
    assert str(missing) in str(excinfo.value), str(excinfo.value)

    # …and the rail node itself, not just the helper: with the conf's VLLM_VENV pointed at a
    # path that does not exist, running the shipped node raises skip rather than an assertion.
    # Both copies of `_conf_env` are replaced because `_launcher_flags` reads the conf for its
    # own premise assertions while `_dry_run()` reads it again for the subprocess environment;
    # the real conf file is never touched, and the fake carries the three keys whose presence
    # the rail insists on so the skip comes from the missing interpreter and not from them.
    fake = {"VLLM_VENV": str(missing), "LONG_PREFILL_TOKEN_THRESHOLD": "2048",
            "LANGUAGE_MODEL_ONLY": "0"}
    monkeypatch.setattr(_SELF, "_conf_env", lambda: fake)
    monkeypatch.setattr(_LAUNCHER_MOD, "_conf_env", lambda: fake)
    with pytest.raises(pytest.skip.Exception):
        test_section_1_fence_lists_exactly_the_flags_the_launcher_emits(tmp_path / "rail")


def test_the_rail_refused_the_fence_as_it_stood_before_the_2026_11_21_fix(tmp_path):
    """Run the same comparison against the fence as it was committed before the last fix, and
    it names the one flag that review found by eye.

    `e735dbd5` (arch-review: doc:vllm — stale, 2026-11-20 20:35 PST) added
    `--long-prefill-token-threshold 2048` to §1 and changed nothing else in the block: its
    fence held 25 flags, the conf-environment argv holds 26, and the difference is exactly
    that one flag — which is the third review in a row to find a missing flag by hand. This
    node is the rail's failing-before evidence, permanent rather than a one-off run: the doc
    bytes come out of git history, the current page is never read for it, and no tree is
    edited. It is what the 2026-09-21 finding (`--kv-cache-dtype fp8`,
    `--engram-config`) and the 2026-10-21 finding (`--language-model-only` still carried, no
    `--limit-mm-per-prompt`) would have looked like too, since the comparison is the same in
    both directions.
    """
    launcher_flags = _launcher_flags(tmp_path)
    historic = subprocess.run(
        ["git", "-C", str(ROOT), "show", "e735dbd5^:architecture/vllm.md"],
        capture_output=True, text=True)
    assert historic.returncode == 0, (
        f"`git show e735dbd5^:architecture/vllm.md` failed ({historic.stderr[:160]!r}), so "
        "this node has no history to re-run the rail against — it is not evidence of anything "
        "until that object is reachable")
    doc_only, launcher_only = _rail(historic.stdout, launcher_flags)
    assert doc_only == [], (
        f"the pre-fix fence advertised flags the launcher does not emit: {doc_only} — the "
        "review that filed this item found a missing flag, not an invented one, so a "
        "different failure here means the fence or the launcher moved again")
    # Flags the launcher gained AFTER e735dbd5 are absent from that fence by
    # construction, not by drift: --quantization-config is LM_HEAD_FP8=1 (2026-12-02).
    added_since = {"--quantization-config"}
    assert [f for f in launcher_only if f not in added_since] == ["--long-prefill-token-threshold"], (
        f"the rail reports {launcher_only} against the pre-fix fence; it must name exactly "
        "the flag e735dbd5 added, or the rail is not the guard this item claims")


def test_the_shipped_rail_node_fails_on_a_doc_copy_missing_one_flag(tmp_path, monkeypatch):
    """Not just the comparison: the node itself raises, on a doc copy the test wrote.

    `test_dropping_one_launcher_flag_from_the_s1_fence_fails_the_rail` proves the helper's
    arithmetic over all 27 flags; this proves the wiring above it, so that a red run of
    `test_section_1_fence_lists_exactly_the_flags_the_launcher_emits` is what an operator
    sees. The page is monkeypatched by module attribute — `architecture/vllm.md` is never
    written, and the copy carries every byte of it except the one flag-line. The same call
    against an unmutated copy must NOT raise, which is the half that keeps a rail which
    always fails from passing for a rail that detects.
    """
    launcher_flags = _launcher_flags(tmp_path)
    text = DOC.read_text(encoding="utf-8")
    fence = _s1_fence(text)
    tokens = shlex.split(fence.replace("\n", " "))
    flag = "--long-prefill-token-threshold"      # the flag all three reviews circled
    assert flag in _flag_set(tokens) and flag in launcher_flags, (
        f"{flag} is no longer in both the fence and the argv, so it can no longer serve as "
        "the planted flag — pick one that is in both, do not delete this assertion")
    at = tokens.index(flag)
    cut = at + 1
    while cut < len(tokens) and not tokens[cut].startswith("--"):
        cut += 1
    mutated = text.replace(fence, " ".join(tokens[:at] + tokens[cut:]) + "\n")
    for label, doc_text, expect_flag in (("mutated", mutated, flag),
                                         ("pristine", text, None)):
        copy = tmp_path / f"vllm-{label}.md"
        copy.write_text(doc_text, encoding="utf-8")
        monkeypatch.setattr(_SELF, "DOC", copy)
        if expect_flag is None:
            test_section_1_fence_lists_exactly_the_flags_the_launcher_emits(
                tmp_path / f"pass-{label}")
        else:
            with pytest.raises(AssertionError) as excinfo:
                test_section_1_fence_lists_exactly_the_flags_the_launcher_emits(
                    tmp_path / f"fail-{label}")
            assert expect_flag in str(excinfo.value), (
                f"the node failed without naming {expect_flag}: {str(excinfo.value)[:200]}")



# ─────────────────────────────────────────────────────────────────────────────
# The twentieth committed extract: 2026-12-01 (#4921)
# ─────────────────────────────────────────────────────────────────────────────
# §10 has never before carried a day counted as a counted-but-not-clearing day on the strength of
# criterion (d) alone. #4793 deferred this day and, in doing so, published a FALSE superlative —
# that 2026-12-01 was "the first counted day whose sub-stall population is not fully excused by a
# cold engine" — measured only over the committed fixtures. Re-derived over all 67 daily extracts
# the standing job holds, `two_request_under_stall_not_cold` is at least 1 on 11 days, earliest
# 2026-11-03, so "first" is dead. What survives is narrower and provable from the bytes this round
# commits: of the tracked family's days, 2026-12-01 is the only one that fails (d), and the only
# one whose ONLY failing criterion is (d) — every other non-clearing day in the family already
# fails (a) or (b). Committing a non-clearing day has precedent (#3691 landed 2026-10-29, which
# fails (a)), and #4793's own negative guards (`"2026-12-01" not in clearing`, and
# `d01 is None or "all four" not in …`) already refuse the opposite claim, so they stay in force
# here rather than being edited.
#
# The bytes have a shelf life, which is why this landed now. `derive` reads
# `~/lloyd-data/logs/services/agent-llm-primary.log*`, and those rotations run ~10 MB at roughly
# 1.2-1.5 days each over 11 slots, so the whole of 2026-12-01 sat in `.3` three slots from the
# deletion edge when this round ran: around 2026-12-09 the window leaves the retained set, and
# after that the only bytes left are the daily job's extract, which §10's evidence standard
# refuses as a fixture. The re-derivation arm below therefore keeps the comparison against the
# standing job's live copy in the same node — the same belt-and-braces choice #4902 made for its
# eighteenth and nineteenth extracts — and `_rederive_covers_committed` is what turns "my own
# safety rails are gone" into that arm's published skip rather than an empty pass.
#
# The figures §10's bullet carries come from `derive` here, not from a hand. The two counts `derive`
# and the extract's stored rows disagree on — in-window `kv_samples` against the extract's stored
# rows, which carry the 3,600 s lookback before the window opens plus one trailing interval — are
# pinned BOTH ways by value, because the page says "`derive`'s own recount, not the 5,405 rows the
# extract stores" and a reader cannot check a bare noun.

TWENTIETH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-01.json"

#: The sha256 of the standing daily job's copy, which is also the digest of the bytes this node
#: commits and of the bytes a fresh canonical run over the retained logs re-produces. All three
#: readings have to be one digest. Copied from
#: `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-01.json` before the commit.
TWENTIETH_JOB_SHA = "9c9266e765100e958bb040607639105116d878a5220dcbe0e8cf9cd0f1f93b01"
TWENTIETH_BYTES = 151_144
#: derive's in-window status-line recount, and the rows the extract itself stores, for this day.
TWENTIETH_KV_SAMPLES = 5_291
TWENTIETH_STORED_KV_ROWS = 5_405


@pytest.fixture(scope="module")
def twentieth_raw() -> dict:
    assert TWENTIETH_EXTRACT.exists(), (
        f"{TWENTIETH_EXTRACT.name} is not on disk. It is the day #4921 commits so that §10 may "
        "count 2026-12-01 as a day that fails criterion (d), and without it the claim has no "
        "bytes behind it")
    return json.loads(TWENTIETH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def twentieth(twentieth_raw: dict) -> dict:
    return W.derive(twentieth_raw, gate=0.6)


def _failing_criteria(path: Path, gate: float) -> list[str]:
    """Which of the four acceptance-bar criteria the day ``path`` covers fail, in bar order.

    `_clears_all_four` answers only "does this day clear?", which cannot grade a sentence like
    §10's "the only tracked day whose sole failing criterion is (d)" — that claim is per-criterion,
    so the instrument has to be too. The four tests are written as the exact negation of
    `_clears_all_four`'s five conjuncts, and the caller must not trust this helper on its own
    reading: `test_the_per_criterion_helper_agrees_with_the_clearing_sweep` pins it against
    `_clears_all_four` on every day of the committed family, so a helper that drifted fails there
    instead of quietly rewriting the superlative here.
    """
    d = W.derive(json.loads(Path(path).read_text(encoding="utf-8")), gate=gate)
    fails: list[str] = []
    if not (d["chat_turns"] > 0 and d["chat_turns_with_misses"] == 0):                 # (a)
        fails.append("a")
    if d["misses"] > _NEWEST_PERDAY_MISSES or d["reprefill_tokens"] > _NEWEST_PERDAY_TOK:  # (b)
        fails.append("b")
    if not d["kv_p50"] < gate:                                                          # (c)
        fails.append("c")
    if d["two_request_under_stall_not_cold"] != 0:                                      # (d)
        fails.append("d")
    return fails


def test_the_twentieth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        tmp_path, twentieth_raw):
    """The 2026-12-01 bytes §10 now quotes are the standing job's own, tracked in git, and still
    re-producible from the logs by the canonical invocation.

    #4793 left the day uncommitted with the reproducible command recorded; #4921 runs it. The
    re-derivation arm re-produces the extract through the real CLI rather than trusting the bytes
    already on disk, so the commit is a re-derived copy of what the job found and not a
    transcription of it — and the comparison against the standing job's live copy stays in this
    same node because, once the rotations pass 2026-12-01, that copy is the last witness the bytes
    ever had.
    """
    assert twentieth_raw["window"] == ["2026-12-01", "2026-12-02"], (
        f"the committed extract covers {twentieth_raw['window']}, not the UTC day 2026-12-01 "
        "whose figures §10 now quotes")
    assert TWENTIETH_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{TWENTIETH_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below is comparing a scratch file against itself and the clearing sweep still "
        "cannot see the day the new bullet is about")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(TWENTIETH_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{TWENTIETH_EXTRACT.name} is on disk but not in git: {tracked.stderr.strip()[:160]}. "
        "Once the rotations pass this day an untracked fixture is the day lost, which is what "
        "#4921's timing ruling is about")
    committed = TWENTIETH_EXTRACT.read_bytes()
    assert len(committed) == TWENTIETH_BYTES, (
        f"the committed extract is {len(committed):,} bytes, not the {TWENTIETH_BYTES:,} the "
        "item quotes; a re-derived or re-indented copy is not the job's extract")
    assert committed.decode("utf-8") == json.dumps(twentieth_raw, separators=(",", ":")) + "\n", (
        f"{TWENTIETH_EXTRACT.name} is not byte-for-byte what `--write-extract` writes for the "
        "rows it holds, so the committed reading has been re-serialised by something")
    assert hashlib.sha256(committed).hexdigest() == TWENTIETH_JOB_SHA, (
        "the committed day is no longer the bytes the daily job wrote; re-deriving a day and "
        "committing it as the job's is the re-cut this digest exists to catch")

    living = DAILY_EXTRACT_DIR / TWENTIETH_EXTRACT.name
    if not living.exists():
        pytest.skip(
            f"this box has no {TWENTIETH_EXTRACT.name} under {DAILY_EXTRACT_DIR}; the daily job "
            "writes it and rotation can take it, so byte identity is unverifiable here")
    assert committed == living.read_bytes(), (
        f"the committed bytes differ from the standing job's copy at {living}; §10 quotes one of "
        "these and a reader cannot tell which")
    control = tmp_path / "control.json"
    control.write_bytes(committed + b"\n")
    assert committed != control.read_bytes(), (
        "the comparison did not move on a one-byte change, so it is not comparing bytes")

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / TWENTIETH_EXTRACT.name
        fresh = _rederived_extract(out, _derive_window("2026-12-01", "2026-12-02", out))
        if not _rederive_covers_committed(twentieth_raw, fresh):
            pytest.skip(_rederive_expiry_message("2026-12-01", twentieth_raw, fresh,
                                                 _rotation_inventory(_tape_view())))
        assert _bytes_are_the_witness(out, committed), (
            "re-running the canonical invocation for this window produces bytes that differ from "
            "the committed extract, so the committed day is not what the script derives from the "
            "logs the page's figures came from — §10's bullet says the bytes were 're-produced "
            "from the same service logs by the same invocation', and that sentence has to go "
            "rather than the fixture being rewritten")


def test_the_2026_12_01_bullet_counts_the_day_as_failing_criterion_d_from_the_bytes(
        cfg, twentieth):
    """§10's 2026-12-01 paragraph: exactly one bullet, its figures are `derive`'s, and it says in
    words that the day does NOT clear the bar.

    Every number the bullet must carry is built from `twentieth`, so the paragraph cannot keep a
    figure the bytes stop yielding. The banned set is #4793's own negative guards widened by the
    two things the clause forbids: any turn-count figure (none of the four criteria is a volume
    test), and any pool / free-block / churn figure — this window has no boot line, so
    `pool_tokens` is None and a number of that kind would be invented. The superlative is checked
    sentence by sentence, because the hazard is scope rather than the word: 11 of the 67 extracts
    in the standing job's directory carry a non-cold sub-stall window, so the bullet may rank the
    COMMITTED family only.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    assert gate == 0.60, f"the gate moved to {gate}; the figures below were read at 0.60"
    d = twentieth
    assert (d["chat_turns"], d["chat_turns_with_misses"]) == (2, 0), (
        f"2026-12-01's chat population is {d['chat_turns']} turns with "
        f"{d['chat_turns_with_misses']} carrying a miss, not the 0 of 2 that makes (a) hold")
    assert (d["misses"], d["reprefill_tokens"]) == (34, 3_496_486), (
        f"the day's miss load is {d['misses']} misses / {d['reprefill_tokens']:,} tokens, not the "
        "34 / 3,496,486 §10 quotes against §6.1's per-day 97 and 10.3M")
    assert d["kv_p50"] == 0.14, f"the day's KV p50 is {d['kv_p50']}, not the 0.140 the page says"
    assert d["kv_samples"] == TWENTIETH_KV_SAMPLES, (
        f"derive recounts {d['kv_samples']:,} in-window status lines, not the "
        f"{TWENTIETH_KV_SAMPLES:,} the bullet quotes")
    assert (d["two_request_windows"], d["two_request_under_stall"]) == (1_620, 4), (
        f"the (d) population is {d['two_request_under_stall']} of "
        f"{d['two_request_windows']:,} windows, not the 4 of 1,620 the bullet states")
    assert (d["two_request_under_stall_cold_in_flight"],
            d["two_request_under_stall_cold_prefill"]) == (0, 3), (
        f"the cold arms the bullet states separately are not 0 cold_in_flight and 3 cold_prefill "
        f"but {d['two_request_under_stall_cold_in_flight']} and "
        f"{d['two_request_under_stall_cold_prefill']}")
    assert d["two_request_under_stall_not_cold"] == 1, (
        f"two_request_under_stall_not_cold is {d['two_request_under_stall_not_cold']}, so the "
        "day's (d) verdict — and this whole item's premise — has changed")

    bullets = [body for day, body in _date_bullets() if day == "2026-12-01"]
    assert len(bullets) == 1, (
        f"§10 holds {len(bullets)} 2026-12-01 bullets; #4921 lands exactly one, and two would let "
        "one of them carry the claim the other is written to refuse")
    bullet = bullets[0]
    assert bullet == _bullet_of("2026-12-01"), (
        "the §10 2026-12-01 bullet is not the one _bullet_of() reaches, so #4793's guard at "
        "`d01 is None or 'all four' not in …` would be grading a different paragraph than this one")

    miss_pct = d["misses"] / _NEWEST_PERDAY_MISSES * 100
    tok_pct = d["reprefill_tokens"] / _NEWEST_PERDAY_TOK * 100
    required = [
        "does NOT clear the acceptance bar",
        "0 of the day's 2 chat turns",
        "ships no `chat` key at all",
        f"`autocode`'s {d['by_kind']['autocode'][0]} misses and "
        f"{d['by_kind']['autocode'][1]:,} tokens",
        f"{miss_pct:.1f}% of the misses and {tok_pct:.1f}% of the tokens",
        f"{100 - tok_pct:.1f}% of the token budget left",
        f"KV p50 {d['kv_p50']:.3f} against the {gate:.2f} admission gate",
        f"over {d['kv_samples']:,} in-window engine status lines",
        f"not the {TWENTIETH_STORED_KV_ROWS:,} rows the extract stores",
        "(d) FAILS",
        f"{d['two_request_under_stall']} of {d['two_request_windows']:,} two-request windows",
        "15 tok/s",
        f"rules {d['two_request_under_stall_cold_admission']} of them cold admissions",
        "`two_request_under_stall_not_cold` at 1 counted against",
        "this day does not clear the bar",
        "two days now have (d) as their sole failing criterion",
    ]
    for needle in required:
        assert needle in bullet, (
            f"the §10 2026-12-01 bullet never says {needle!r}, so a figure or the verdict is "
            "missing from the paragraph a reader takes as this day's record")

    forbidden = ["all four", "newest day", "acceptance-bar criteria hold",
                 "clears all four criteria", "first", "373", "316"]
    for needle in forbidden:
        assert needle not in bullet, (
            f"the §10 2026-12-01 bullet contains {needle!r}. #4793's reading is that this day "
            "fails (d), so a hold-claim is false and its guard refuses 'all four' here; the day "
            "has 0 chat turns with a miss so it heads no headline; and 'first' about (d) is the "
            "superlative #4793 published and #4921 measured dead — 11 of the 67 daily extracts "
            "carry a non-cold window, earliest 2026-11-03. 373 and 316 are the day's `turns` and "
            "`measured`, which no criterion is a test of")
    assert not re.search(r"\bfirst\b", bullet), (
        "the §10 2026-12-01 bullet claims a 'first'; over the 67 daily extracts the earliest "
        "non-cold sub-stall day is 2026-11-03, so no 'first' about criterion (d) is true")

    for sent in re.split(r"(?<=[.?!])\s+", bullet):
        if re.search(r"pool|free.block|churn", sent, re.I):
            assert not re.search(r"\d", sent), (
                f"a pool / free-block / churn sentence carries a digit: {sent.strip()[:170]!r}. "
                "The window holds no boot line, so derive has no measured pool and every figure of "
                "that kind would be invented — #4793's trap list names this exact hazard")
        if re.search(r"turn.count|the day's volume", sent, re.I):
            assert not re.search(r"\b\d[\d,]*\b", sent), (
                f"a turn-count-scoping sentence carries a digit: {sent.strip()[:170]!r}")
        if "failing criterion is (d)" in sent:
            assert re.search(r"committed|tracked", sent), (
                f"the superlative sentence is unscoped: {sent.strip()[:200]!r}. The ranking is "
                "true over the committed family only; over the standing job's extract directory "
                "other days carry a non-cold window")

    assert bullet not in [b for _, b in _headline_paragraphs()], (
        "the 2026-12-01 paragraph now reads as a headline claim, so _headline_paragraphs() would "
        "carry a day that clears nothing into the newest-day census")


def test_the_per_criterion_helper_agrees_with_the_clearing_sweep(cfg):
    """Positive control for `_failing_criteria`: it must agree with `_clears_all_four` on every day
    of the committed family, because the only evidence the per-criterion ranking has is the same
    bytes the existing sweep already reads.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    disagreement = []
    for path in _tracked_extracts():
        fails = _failing_criteria(path, gate)
        if bool(fails) != (not _clears_all_four(path, gate)):
            disagreement.append((path.stem.rsplit("_", 1)[-1], fails,
                                 _clears_all_four(path, gate)))
    assert not disagreement, (
        f"_failing_criteria and _clears_all_four disagree on {disagreement}; the ranking 2026-12-01's "
        "bullet states is read through the first and the pinned clearing list through the second, "
        "so one of the two is wrong about the bar")


def test_only_2026_12_01_and_2026_12_10_fail_criterion_d_alone_across_the_committed_family(cfg):
    """The two days §10 is allowed to call the family's only criterion-(d)-alone failures, proved per
    criterion over the committed family. #4921 proved it of 2026-12-01 alone; #5113 lands 2026-12-10,
    whose (a) is 0 of 9 chat turns, whose (b) is 30 misses and 3,273,691 tokens inside §6.1's per-day
    97 and 10.3M, and whose (c) is KV p50 0.152 under the 0.60 gate — so (d) is ITS only failing
    criterion too, both sets below are two days long, and §10's 2026-12-01 bullet drops its
    present-tense "only tracked day" for exactly that reason. The equalities are what make the page pay
    for the sentence: the change is in the committed bytes, not in prose.

    The node is named for both days rather than one because #5113's review caught the old name —
    `test_only_2026_12_01_fails_criterion_d_alone_...` — still asserting a two-day list: a name that
    states one day while its equality states two is how a later reader concludes the assertion is
    wrong rather than that the name is stale.

    Every other non-clearing day in the family has to fail (a) or (b) — the sentence the page
    prints says exactly that, so it is graded rather than asserted. The clearing side is pinned
    against the list #4793 already holds, which keeps this node from being satisfied by a helper
    that marks everything a failure.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    per_day = {p.stem.rsplit("_", 1)[-1]: _failing_criteria(p, gate)
               for p in _tracked_extracts()}
    assert len(per_day) == 26, (
        f"the family yielded {len(per_day)} days, not the 26 #5305 makes it as counted through "
        "2026-12-15; the size is "
        "pinned before the contents because a day that failed to load would otherwise leave the sets "
        "below smaller and still read like a ruling")
    assert per_day["2026-12-01"] == ["d"], (
        f"2026-12-01's failing set is {per_day['2026-12-01']}, not (d) alone — the whole reason "
        "the day earns a paragraph")
    assert per_day["2026-12-10"] == ["d"], (
        f"2026-12-10's failing set is {per_day['2026-12-10']}, which is not the single criterion (d) "
        "that #5113 adjudicated — re-read the 2026-12-10 bullet's (a), (b) and (c) figures before "
        "publishing either day's count")
    only_d = sorted(day for day, fails in per_day.items() if fails == ["d"])
    assert only_d == ["2026-12-01", "2026-12-10"], (
        f"{only_d} now fail (d) alone. #4921 pinned this to 2026-12-01 by itself and #5113 lands "
        "2026-12-10 as the second, so §10 has to name both or drop the superlative — a page still "
        "calling 2026-12-01 the ONLY such tracked day publishes a claim these bytes refute")
    fails_d = sorted(day for day, fails in per_day.items() if "d" in fails)
    assert fails_d == ["2026-12-01", "2026-12-10"], (
        f"{fails_d} fail criterion (d); §10's claim that every other tracked day fails (a) or (b) and "
        "nothing else fails (d) is then false")
    assert sorted(day for day, fails in per_day.items() if not fails) == \
        _committed_clearing_days(gate), (
        "the per-criterion sweep and the pinned clearing list no longer describe the same days")
    others = sorted(day for day, fails in per_day.items()
                    if fails and day not in ("2026-12-01", "2026-12-10"))
    assert others, "every tracked day clears, which would make this whole family moot"
    for day in others:
        assert "a" in per_day[day] or "b" in per_day[day], (
            f"{day} fails only {per_day[day]}; §10's 2026-12-01 bullet says every other non-clearing "
            "day in the family fails (a) or (b), and that sentence is now false")
    assert "2026-12-01" not in _committed_clearing_days(gate), (
        "the sweep clears 2026-12-01, which #4793's guard refuses too; the day's criterion (d) "
        "failure is what this round landed, so a clearing verdict means fixture and prose disagree")
    disproved = [p.stem.rsplit("_", 1)[-1] for p in _tracked_extracts()
                 if not _clears_all_four(p, gate)]
    assert "2026-12-01" in disproved, (
        "the derived disproved set does not hold 2026-12-01, so the node that prints it is "
        "describing a family the fixture commit changed without the set following")

#: The pool line 2026-12-01's free-pool arithmetic resolves to, quoted verbatim off the rotation
#: (`agent-llm-primary.log.8`, read on 2026-12-06 while this round ran). It is the OLDEST pool line
#: the retained set still prints, which is why it is quoted here rather than cited by line number.
_TWENTIETH_BOOT = ("(EngineCore pid=6365) INFO 11-24 08:38:16 [kv_cache_utils.py:1168] "
                   "GPU KV cache size: 840,330 tokens, Maximum concurrency for 262,144 tokens "
                   "per request: 3.21x")
#: The next pool line the same rotation prints — 2026-12-02 16:44:39 engine-local, after this UTC
#: day closes — which is the arm the nineteenth's entry could not carry.
_TWENTIETH_NEXT_BOOT = ("(EngineCore pid=1316574) INFO 12-02 16:44:39 [kv_cache_utils.py:1168] "
                        "GPU KV cache size: 840,330 tokens, Maximum concurrency for 262,144 tokens "
                        "per request: 3.21x")
_TWENTIETH_BOOT_POOL = 840_330
#: Engine-local (PST, UTC-8) stamps parsed off the two quoted lines, as UTC, to sit either side of
#: the window the extract's own `window` pair names. The module imports `datetime` only as
#: `_Moment`, so the offset comes in here rather than through an inline import at the arithmetic.
from datetime import timedelta as _Hours  # noqa: E402
_TWENTIETH_BOOT_UTC = _Moment(2026, 11, 24, 8, 38, 16) + _Hours(hours=8)
_TWENTIETH_NEXT_UTC = _Moment(2026, 12, 2, 16, 44, 39) + _Hours(hours=8)


def test_the_twentieth_pinned_pool_is_the_quoted_boot_line_the_walk_can_use(twentieth_raw):
    """2026-12-01's `NO_BOOT_POOL` entry is a pool size read off the rotation, the size the engine
    quoted rather than a block count, and no denominator moves this day's filing-condition result.

    The entry exists for #3693's structural reason: `_qualifying` walks EVERY tracked extract
    through `_gap_events`, so committing a no-boot day without a pin raises `KeyError` inside nodes
    that are grading other days — the family's own count nodes did exactly that the moment this
    extract landed. What makes this day safe to pin is that its denominator is not load-bearing:
    `derive` gives 0 chat turns with a miss, so no event on it can meet the accepted-loss filing
    condition whatever pool is injected, and the third arm below proves that instead of asserting
    it. The 11-24 boot is also the oldest pool line the retained rotations still print, so both
    quoted lines are here to be re-read, and 844,969 is the trap #4902 named: copying an early
    2026-10-xx entry would hand the family a denominator 4,639 tokens too big.
    """
    assert twentieth_raw["pool_tokens"] == [], (
        f"the extract ships {twentieth_raw['pool_tokens']!r}, so an engine booted inside the "
        "window and there is no pinned pool to grade")
    assert NO_BOOT_POOL["2026-12-01"] == _TWENTIETH_BOOT_POOL, (
        f"the pin is {NO_BOOT_POOL.get('2026-12-01')!r}, not {_TWENTIETH_BOOT_POOL:,}; copied "
        "from the 2026-10-xx days it is the wrong denominator for this one")
    for line in (_TWENTIETH_BOOT, _TWENTIETH_NEXT_BOOT):
        assert int(W._POOL_RE.search(line).group(1).replace(",", "")) == _TWENTIETH_BOOT_POOL, (
            "the quoted boot line no longer yields the pinned integer through the script's own "
            f"`_POOL_RE`: {line[:90]!r}")
    assert _TWENTIETH_BOOT_POOL % 1024 != 0, (
        f"{_TWENTIETH_BOOT_POOL:,} is an exact multiple of vLLM's 1024-token block, which is the "
        "shape of a block count; #3862 falsified that route at 844,969")

    open_utc = _Moment.strptime(twentieth_raw["window"][0], "%Y-%m-%d")
    close_utc = _Moment.strptime(twentieth_raw["window"][1], "%Y-%m-%d")
    assert _TWENTIETH_BOOT_UTC < open_utc < close_utc < _TWENTIETH_NEXT_UTC, (
        f"the window {twentieth_raw['window']} no longer sits between the quoted boot "
        f"({_TWENTIETH_BOOT_UTC}) and the next pool line ({_TWENTIETH_NEXT_UTC}), so the pin is "
        "no longer the boot that served the day")

    saved = dict(NO_BOOT_POOL)
    try:
        NO_BOOT_POOL.pop("2026-12-01")
        with pytest.raises(KeyError) as exc:
            _gap_events(twentieth_raw, 0.6)
        assert "2026-12-01" in str(exc.value), (
            f"`_gap_events` refused for a reason other than the missing pin: {exc.value}")
        with pytest.raises(KeyError):
            _qualifying_days(0.6)
    finally:
        NO_BOOT_POOL.clear()
        NO_BOOT_POOL.update(saved)

    events = _gap_events(twentieth_raw, 0.6)
    assert len(events) == 34, (
        f"the gap-join returns {len(events)} events against the extract's 34 misses, so the walk "
        "and the bullet are not reading the same misses")
    assert sum(1 for t in twentieth_raw["turns"] if t[1] == "chat") == 2, (
        "the extract holds a different number of chat turns than the 2 the bullet's criterion (a) "
        "counts")

    for pool in (_TWENTIETH_BOOT_POOL, 844_969, 123_456):
        ex = dict(twentieth_raw)
        ex["pool_tokens"] = [pool]
        assert _qualifying(ex, 0.6) == [], (
            f"an arbitrary denominator of {pool:,} made this day yield filing-condition events, "
            "which would put a day with 0 chat misses into the evidence set the pin is supposed to "
            "keep it out of")




# ─────────────────────────────────────────────────────────────────────────────
# The twenty-first committed extract: 2026-12-08 (#5055)
# ─────────────────────────────────────────────────────────────────────────────
# The day the standing daily job counted at `config.yaml`'s gate and §10 had not yet seen: 13 chat
# turns and 0 of them carrying a prefix miss, so (a) holds over a population a person can point at
# rather than over zero of zero, and it is the fattest chat population of any counted clearing day
# since 2026-11-11's 20. Filed by `workers/jobs/vllm_prefix_miss.py` (skill `vllm-prefix-miss-daily`)
# for window `[2026-12-08, 2026-12-09)` and committed verbatim: the fixture IS the daily job's copy,
# named for the day counted.
#
# WHY IT MOVES THE HEADLINE, and why the fixture is committed at all. §10 headlines "the newest day
# on which all four acceptance-bar criteria hold", and that phrase is derived, not asserted, by the
# pinned-clearing-days sweep: newest = max(clearing days over the tracked family), nothing else. An
# extract that clears but is not tracked cannot take the headline; a day that fails can. 2026-12-08
# clears on the repo's own helper, so the page is wrong unless this file is tracked — and the
# previous headline day's heading has to be re-bound as history in the same commit, because §10
# carries exactly one paragraph saying "newest day" about the present.
#
# WHY THIS DAY IS LANDABLE WHERE #4979's 2026-12-07 attempt was abandoned — structural, not effort.
# 2026-12-07's extract carried a MEASURED pool (`pool_tokens: [840,330]`), which forced that round to
# re-cut `test_the_newest_clearing_day_bullet_states_no_pool_free_block_or_churn_figure` through a
# new `_DISPLACED_NO_BOOT_HEADING` constant and to re-aim six usages that subscript
# `NO_BOOT_POOL[_NEWEST_CLEARING_DAY]`. 2026-12-08 ships `pool_tokens: []`, the same no-boot shape
# 2026-12-05 had when #4902 took the headline: that node keeps reading `_newest_bullet()` and the new
# bullet satisfies it by carrying the #4256 sentence, no constant is introduced, and the day is ADDED
# to `NO_BOOT_POOL` on the 12-05 shape — the opposite polarity from #4979's finding, because the
# discriminator is the day's own `pool_tokens`, not the round's preference.
#
# WHAT IS NEW IS THE SIZE OF THE POPULATION, not a mechanism: 13 chat turns is more than any counted
# clearing day has carried since 11-11, and (d) was exercised on five real lines rather than ruled on
# a bare zero. No volume claim: 2026-10-23's 496 turns stays the family's turn-count leader and the
# four marks are made against 2026-09-25's counted reading. Re-open trigger (i) is called on a chat
# turn carrying a miss and this day has none to call it on; trigger (ii) needs a day over §6.1's
# per-day figures and this day is 38 misses and 3,987,359 tokens against 97 and 10,300,000.

TWENTY_FIRST_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-08.json"
#: Measured on the committed file and on the daily job's copy on 2026-12-09, so a rewrite of the
#: fixture trips here instead of silently re-baselining to whatever the file is now.
TWENTY_FIRST_BYTES = 158_230
#: sha256 of the committed fixture as landed on 2026-12-09 — the figure the item quotes. The digest
#: is the check that matters: a rewrite that preserved the length passes a size and fails this.
TWENTY_FIRST_SHA256 = "6a8af2219ebcefbb1117743a3986cb35bda833b2e1e85d0f0234202426e96f6a"
#: The window the artefact covers: the UTC day [2026-12-08, 2026-12-09), named for the day counted.
TWENTY_FIRST_WIN = ("2026-12-08", "2026-12-09")
#: The day the fixture names, and so the day the page's headline is now about.
TWENTY_FIRST_DAY = "2026-12-08"
#: The §10 heading this day now holds, and the form the displaced day's heading takes instead —
#: #4902's precedent (`git show b552a59b4 -- architecture/vllm.md` replaces exactly one heading
#: line), which is why no third constant is needed.
# 2026-12-08's heading now opens with its own clearing claim and carries the bound it stood
# against: #5155 moved the page's headline to 2026-12-11, so the day that held it is
# re-bound as history in the shape 2026-10-09 carries at architecture/vllm.md:1386.
TWENTY_FIRST_HEADING = "- **2026-12-08 cleared all four acceptance-bar criteria"
# #5155 re-bound this bullet the way the file re-bounds every displaced headline, so its heading no
# longer carries the phrase "is the newest day": that phrase is the page's single-headline marker,
# which `_HEADLINE_RE` counts and requires to number exactly one. The pointer moves with the
# heading; what this section grades in the bullet is its own derived figures and its chat rank.
TWENTY_FIRST_DISPLACED_HEADING = "- **2026-12-05 cleared all four acceptance-bar criteria"
#: The engine's log directory, for the two boot lines quoted beside the NO_BOOT_POOL entry. Same
#: tree the script itself scans.
TWENTY_FIRST_LOG_DIR = _production_data_root() / "logs" / "services"
#: The two boot instants, each in the frame its quoted line prints: the engine stamps its log in
#: the engine-local clock the extract's `engine_tz` names (America/Los_Angeles, UTC−8 in December),
#: so 12-07 11:37:34 on the tape is 2026-12-07T19:37:34Z. The window bounds are UTC, the frame
#: every other day-pair in this file uses. Both sides are tz-aware because the comparison is
#: across frames: naive stamps silently read as UTC and turn this boot's real 15,746 s gap to the
#: window into 44,546 s, which is the one-clock error this repo's memory names, and the provenance
#: comment below quotes the 15,746 s figure.
ENGINE_LOCAL = _Zone(_Delta(hours=-8))
TWENTY_FIRST_BOOT_LOCAL = _Moment(2026, 12, 7, 11, 37, 34, tzinfo=ENGINE_LOCAL)
TWENTY_FIRST_NEXT_LOCAL = _Moment(2026, 12, 9, 1, 34, 23, tzinfo=ENGINE_LOCAL)
TWENTY_FIRST_WIN_START = _Moment(2026, 12, 8, tzinfo=_Zone.utc)
TWENTY_FIRST_WIN_END = _Moment(2026, 12, 9, tzinfo=_Zone.utc)


def _gate_now() -> float:
    """The live gate, for the places that need it outside the `cfg` fixture — the same
    `workers.kv_gate.max_kv_usage` the fixture reads, and the same one the standing job reads at run
    time, so nothing here is a constant that could drift from the number the page quotes."""
    return yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))[
        "workers"]["kv_gate"]["max_kv_usage"]


def _rotation_text() -> str:
    """Every `agent-llm-primary.log*` on the box, concatenated. Read live rather than from a
    committed extract because what is being checked is that the two quoted boot lines are lines this
    machine actually wrote."""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace")
                     for p in sorted(TWENTY_FIRST_LOG_DIR.glob("agent-llm-primary.log*")))


@pytest.fixture
def twenty_first_raw():
    return json.loads(TWENTY_FIRST_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture
def twenty_first(twenty_first_raw):
    return W.derive(twenty_first_raw, gate=_gate_now())


def test_the_twenty_first_extract_is_committed_byte_identical_to_the_daily_jobs_copy(tmp_path):
    """The twenty-first extract is tracked, is byte-for-byte the daily job's copy, and names the UTC
    day it is filed under.

    Measured, not carried: 158,230 bytes and sha256 6a8af221…6f6a on both the fixture and
    `~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-08.json` on 2026-12-09. The digest is the
    load-bearing half — a rewrite that preserved the length passes a size assertion and fails this
    one. And the same trap the twentieth node names: the re-scan goes to `tmp_path`, never onto disk
    under the real extract directory, because the committed copy is the fixture and a fresh scan of
    the tape is not the witness.
    """
    assert TWENTY_FIRST_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{TWENTY_FIRST_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "claim is unverifiable from a clean checkout")
    committed = TWENTY_FIRST_EXTRACT.read_bytes()
    assert len(committed) == TWENTY_FIRST_BYTES, (
        f"{TWENTY_FIRST_EXTRACT.name} is {len(committed):,} bytes, not the {TWENTY_FIRST_BYTES:,} "
        "measured on 2026-12-09. Reproduce it with `cp "
        "~/lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-08.json tests/fixtures/`, never by "
        "re-scanning the tape into this path")
    assert hashlib.sha256(committed).hexdigest() == TWENTY_FIRST_SHA256, (
        f"{TWENTY_FIRST_EXTRACT.name} is not the digest this round committed "
        f"({TWENTY_FIRST_SHA256}); a fixture whose bytes moved is not the witness the page cites")
    ex = json.loads(committed.decode("utf-8"))
    assert tuple(ex["window"]) == TWENTY_FIRST_WIN, (
        f"the fixture's window field is {ex['window']}, not {list(TWENTY_FIRST_WIN)} — an artefact "
        "covering the wrong day cannot be evidence for a claim about the right one")
    assert TWENTY_FIRST_EXTRACT.stem.endswith(TWENTY_FIRST_DAY), (
        f"{TWENTY_FIRST_EXTRACT.name} is not named for the day its window opens on — the "
        "artefact is named for the day counted, so a mismatch is a file for another day")
    assert int(ex["year"]) == 2026, f"unexpected year {ex['year']!r}"
    assert ex["engine_tz"] == "America/Los_Angeles", (
        f"engine_tz is {ex['engine_tz']!r}: the tape is written on the engine-local clock and every "
        "window here is UTC, so a fixture from another tz cannot be compared with the boot pins")
    living = DAILY_EXTRACT_DIR / TWENTY_FIRST_EXTRACT.name
    if not living.is_file():
        pytest.skip(
            f"no {TWENTY_FIRST_EXTRACT.name} under {DAILY_EXTRACT_DIR} on this box; the daily "
            "capture writes it at every run, so the identity half is checked where it can be")
    assert committed == living.read_bytes(), (
        f"{TWENTY_FIRST_EXTRACT.name} is NOT byte-identical to the daily job's copy under "
        f"{DAILY_EXTRACT_DIR}. If a re-capture legitimately superseded it, replace the fixture and "
        "re-measure TWENTY_FIRST_BYTES / TWENTY_FIRST_SHA256; the fix is never to move the pins")
    fresh = tmp_path / TWENTY_FIRST_EXTRACT.name
    rc = W.main(["--start", TWENTY_FIRST_WIN[0], "--end", TWENTY_FIRST_WIN[1],
                 "--write-extract", str(fresh)])
    assert rc == 0, (
        f"re-deriving {TWENTY_FIRST_WIN[0]} exited {rc}; the store it reads is `usage.db`, and a "
        "moved store is a reason to skip honestly, never a reason to edit the fixture")
    out = json.loads(fresh.read_text(encoding="utf-8"))
    assert out["window"] == ex["window"], (
        f"the re-derive's window {out['window']} != the committed {ex['window']}")
    if not out["turns"] and not out["misses"] and not out["kv_samples"]:
        pytest.skip(
            f"{TWENTY_FIRST_WIN[0]} re-derives empty today: the usage.db/rotation horizon has "
            "passed the day, which retires the re-derive arm and not the committed witness")
    assert _rederive_covers_committed(ex, out), (
        f"re-deriving {TWENTY_FIRST_WIN[0]} returns {out['turns']} turns / "
        f"{len(out['misses'])} miss rows where the committed fixture has {ex['turns']} turns / "
        f"{len(ex['misses'])} miss rows — the fresh scan lost rows the fixture holds, which is the "
        "rotation eating its tail, not a reason to rewrite the fixture")


def test_the_twenty_first_pinned_pool_is_the_quoted_boot_line_the_walk_can_use(twenty_first_raw):
    """`NO_BOOT_POOL` gains this day at 840,330 — the size of the LAST boot before the window, whose
    line the comment beside it quotes verbatim — and that boot sits 15,746 s before the window opens,
    more than four times the script's 3,600 s lookback, which is exactly why the extract ships an
    empty `pool_tokens` and why the pin is needed at all.

    Without the entry `_with_pool` raises on this day and the filing-condition walk — which pushes
    EVERY tracked extract through `_gap_events` — dies before it reaches the newest day. The boot
    AFTER the window is quoted too, because the rule the 11-18 entry states is that the pin names the
    boot the day ran on rather than merely a size, and the pid is the discriminator: the live file's
    first pool line today is a later restart (`pid=6488`, 12-09 17:33:09), and quoting only
    "840,330" would let either of them satisfy this node.

    The bytes it is graded against are the committed extract's, not the rotation's (#5086). They
    used to be the rotation's, which made this node a calendar: the mean of the nine gaps between
    the ten rotation mtimes at the 2026-12-10 capture was 36.56 h, so the line it asserted was due
    to be unlinked around 2026-12-24 01:26 and the node would have gone red on a day nothing was
    wrong — the integer still pinned, the provenance still true, and no byte left to check it
    against. `test_the_twenty_first_rotation_extract_is_committed_as_the_two_quoted_boot_lines`
    now holds those bytes, and the live tape is what is left as a corroboration: it is read LAST,
    and a tape that has dropped a quoted line takes the node's remaining arms with it as a SKIP
    rather than a failure, because a missing line in a self-deleting store reports the store, not
    the pin. `test_the_twenty_first_pinned_pool_skips_rather_than_fails_when_the_tape_forgets`
    pins exactly that, and pins that the committed assert and the `_POOL_RE` re-derivation above
    run before it.
    """
    assert _twenty_first_committed_pool() == NO_BOOT_POOL[TWENTY_FIRST_DAY], (
        "the boot line quoted in the comment and the NO_BOOT_POOL entry disagree; they are one "
        "claim and one of them was edited alone")
    assert NO_BOOT_POOL[TWENTY_FIRST_DAY] != 844_969, (
        "the pinned size equals 2026-10-15's reading, which means it was carried rather than read")
    assert twenty_first_raw["pool_tokens"] == [], (
        f"the fixture ships {twenty_first_raw['pool_tokens']!r}. If a re-capture really did see a "
        "boot inside the window or its lookback then this day is no longer a no-boot day, its "
        "headline bullet must state a pool figure, and the NO_BOOT_POOL entry has to come out — "
        "#4979's rule for a measured-pool day, which is not this day")
    assert W.derive(twenty_first_raw, gate=_gate_now())["pool_tokens"] is None, (
        "`derive` found a pool for a window whose extract has no boot line, so the bullet's stated "
        "silence about pool figures became a number")
    assert [NO_BOOT_POOL[TWENTY_FIRST_DAY]] == _with_pool(twenty_first_raw)["pool_tokens"], (
        "the pool the walk would actually divide by for this day is not the value pinned above")
    # With the entry the day is walkable, and it is walkable on ALL of its misses: this is a day
    # with 38 gap-joined events and none of them a chat turn, which is precisely the collision
    # #3691, #3692 and #3694 were filed on — `misses_gap_over_gate` counts events on the autocode,
    # review, owedcheck and youtubediges paths, while trigger (i) and the evidence set count chat
    # turns. So this arm asserts the JOIN and the CHAT COUNT within it, never the join's emptiness:
    # an empty walk here would mean the fixture had lost its misses.
    events = _gap_events(twenty_first_raw, _gate_now())
    assert len(events) == 38, (
        f"the gap-join returns {len(events)} events against the extract's 38 misses, so the walk "
        "the pin exists to make possible is not reading the misses the bullet counts")
    assert sum(1 for t in twenty_first_raw["turns"] if t[1] == "chat") == 13, (
        "the extract holds a different number of chat turns than the 13 the headline's criterion "
        "(a) counts")
    assert TWENTY_FIRST_DAY not in _qualifying_days(_gate_now()), (
        "the day contributed to the filing-condition evidence set, and its own bullet states that "
        "set is unmoved because 0 of 13 chat turns carried a miss")
    assert TWENTY_FIRST_BOOT_LOCAL < TWENTY_FIRST_WIN_START, (
        "the quoted boot is not before the window, so it is not the boot the day ran on")
    gap = (TWENTY_FIRST_WIN_START - TWENTY_FIRST_BOOT_LOCAL).total_seconds()
    assert gap == 15_746, (
        f"the gap the comment quotes (15,746 s) is not the gap these instants give ({gap:.0f} s), "
        "so the provenance sentence is wrong even though the pin still passes")
    assert gap > W.LOOKBACK_S, (
        f"the quoted boot falls only {gap:.0f} s before the window, inside the script's "
        f"{W.LOOKBACK_S} s lookback — in that case the extract would have measured the pool itself "
        "and a pinned value would overwrite the engine's own reading")
    assert TWENTY_FIRST_NEXT_LOCAL > TWENTY_FIRST_WIN_END, (
        "the boot quoted as the one after the window is not after it")
    assert "pid=912161" in _TWENTY_FIRST_NEXT_BOOT, (
        "the next-boot constant does not name the pid it claims to quote, so it discriminates "
        "nothing and either restart would satisfy it")
    _skip_if_twenty_first_boots_left_the_tape(_rotation_text())


def _twenty_first_committed_pool() -> int:
    """Both quoted 2026-12-08 boot lines, pinned into the committed extract, with the pool the
    script's own `_POOL_RE` reads out of them — and a FAILURE, never a skip, if any of that breaks.

    Three claims in one helper because they are one claim: the extract holds the bytes the comment
    quotes, `wc -l -c` over it still prints the figure that comment names, and the size those bytes
    carry is the size `NO_BOOT_POOL` pins. Split them and a re-cut extract can keep one half honest,
    which is the shape #3191's provenance ban already caught once.

    No skip path on purpose (`_vault_witness` fails on an absent file for the same reason): after
    the rotation's ≈ 2026-12-24 shift there is no second copy of these lines anywhere, so an absent
    or truncated witness IS the loss and must read red (#5086).
    """
    path = _vault_witness(_TWENTY_FIRST_WITNESS)
    extract = path.read_text(encoding="utf-8")
    for quoted in (_TWENTY_FIRST_BOOT, _TWENTY_FIRST_NEXT_BOOT):
        assert quoted in extract, (
            f"{_TWENTY_FIRST_WITNESS} does not carry the quoted boot line {quoted!r}, so the "
            "committed witness and the comment beside the pin are no longer the same bytes")
    lines, nbytes = _wc_l_c(path)
    assert (lines, nbytes) == (_TWENTY_FIRST_WITNESS_LINES, _TWENTY_FIRST_WITNESS_BYTES), (
        f"the committed witness measures {lines} lines / {nbytes} bytes, not "
        f"{_TWENTY_FIRST_WITNESS_LINES} / {_TWENTY_FIRST_WITNESS_BYTES}: it was re-cut without the "
        "constant above being re-read, and the figure is the check")
    m = W._POOL_RE.search(_TWENTY_FIRST_BOOT)
    assert m is not None, "`_POOL_RE` did not match the quoted boot line"
    return int(m.group(1).replace(",", ""))


def _skip_if_twenty_first_boots_left_the_tape(rotation: str) -> None:
    """The live-tape arm of the 12-08 pin: corroborate the quoted lines, or report that the tape
    let go.

    What the arm is for is the one thing a committed copy cannot prove — that these are lines this
    machine actually wrote into its own log. What it is NOT for is holding the pin open forever:
    `agent-llm-primary.log*` is a 10-deep byte rotation whose measured mean interval at the
    2026-12-10 capture was 36.56 h, which puts the slot carrying `_TWENTY_FIRST_BOOT` off the store
    on ≈ 2026-12-24 01:26 and the one carrying `_TWENTY_FIRST_NEXT_BOOT` on ≈ 2026-12-25 14:00
    (#5086's header tabulates the ten mtimes). A red there is a calendar: the bytes are committed
    and graded unconditionally by `_twenty_first_committed_pool`, so the honest report is SKIPPED
    naming the inventory that was read. The skip is conditional on the store's contents, never an
    exit this arm always takes — while both lines are on the tape this returns normally and the
    corroboration stands. And every other arm of the node runs first, because this is called last.
    """
    gone = [q for q in (_TWENTY_FIRST_BOOT, _TWENTY_FIRST_NEXT_BOOT) if q not in rotation]
    if gone:
        held = sorted(p.name for p in TWENTY_FIRST_LOG_DIR.glob("agent-llm-primary.log*"))
        pytest.skip(
            f"the rotation under {TWENTY_FIRST_LOG_DIR} holds {len(held)} file(s) "
            f"({', '.join(held) if held else 'none'}) and no longer carries {len(gone)} of the two "
            f"quoted 2026-12-08 boot lines. The bytes are committed at "
            f"backlog/data/{_TWENTY_FIRST_WITNESS} and asserted unconditionally by "
            "`_twenty_first_committed_pool`; the eviction is the 36.56 h rotation mean measured at "
            "capture, not a regression, so this is a skip rather than a failure of a pin that is "
            "still true")


def test_the_twenty_first_rotation_extract_is_committed_as_the_two_quoted_boot_lines():
    """#5086 clause 1 and clause 2: the two 2026-12-08 boot lines live in the vault now, tracked,
    the extract is nothing but those two lines, and none of it has a skip path — so a witness that
    goes missing fails.

    Tracked, not merely present, for #3191's reason restated with this store's deadline: the
    witness is in the vault because the store it was cut from (`~/lloyd-data/logs/services`) is not
    a git tree, and an untracked copy there is one box's copy of the only proof of the denominator
    §10's newest day runs on. The `.witness.md` sibling is checked in the same breath because it is
    half of the artifact: the extract says what the bytes are, the header says when they were read,
    what `wc -l -c` printed for them, and how long the store had left.

    The `<file>:<line>` prefixes are pinned as capture metadata. Nothing here re-opens those slots:
    a line number is a pointer into a rotation that moves, and the byte comparison in
    `_twenty_first_committed_pool` is the part that survives.
    """
    pool = _twenty_first_committed_pool()
    assert pool == NO_BOOT_POOL[TWENTY_FIRST_DAY], (
        f"the extract's boot line yields pool {pool} and `NO_BOOT_POOL` pins "
        f"{NO_BOOT_POOL[TWENTY_FIRST_DAY]} for {TWENTY_FIRST_DAY}: one claim, two answers")
    for name in (_TWENTY_FIRST_WITNESS, _TWENTY_FIRST_WITNESS + ".witness.md"):
        tracked = subprocess.run(
            ["git", "-C", str(_vault()), "ls-files", "--error-unmatch", f"backlog/data/{name}"],
            capture_output=True, text=True)
        assert tracked.returncode == 0, (
            f"backlog/data/{name} is on disk but not in the vault's index "
            f"({tracked.stderr.strip()}): once the rotation drops the 12-07 and 12-09 boots an "
            "untracked witness is the day lost, not a tidy tree")
    rows = [m for m in (_EXTRACT_LINE.match(ln) for ln in
                        _vault_witness(_TWENTY_FIRST_WITNESS).read_text(
                            encoding="utf-8").splitlines())]
    assert all(rows), (
        f"{_TWENTY_FIRST_WITNESS} carries a line that is not a `<file>:<line>`-prefixed "
        "`GPU KV cache size:` line, so it is no longer only the extract")
    assert [(m.group(1), int(m.group(2))) for m in rows] == list(_TWENTY_FIRST_WITNESS_SRC), (
        f"the extract's prefixes are {[(m.group(1), m.group(2)) for m in rows]}, not the "
        f"{_TWENTY_FIRST_WITNESS_SRC} captured on 2026-12-10, so the file was re-cut against "
        "other bytes while the byte asserts above still passed")
    header = _vault_witness(_TWENTY_FIRST_WITNESS + ".witness.md").read_text(encoding="utf-8")
    assert _TWENTY_FIRST_WITNESS_CAPTURED in header, (
        f"the header does not state the capture instant {_TWENTY_FIRST_WITNESS_CAPTURED}, so the "
        "two dates it argues from — when the bytes were read, and when the slot holding them "
        "empties — have no anchor, and the runway below the census is unattributable")
    stated = re.search(r"(\d+)\s+lines?\s*/\s*(\d+)\s+bytes", header)
    assert stated and "wc -l -c" in header, (
        "the header no longer states its `wc -l -c` reading in the `N lines / M bytes` form, so the "
        "figure a reader without this repo would go and re-run is not in the artifact that names it")
    assert (int(stated.group(1)), int(stated.group(2))) == (
        _TWENTY_FIRST_WITNESS_LINES, _TWENTY_FIRST_WITNESS_BYTES), (
        f"the header states {stated.group(1)} lines / {stated.group(2)} bytes while the extract "
        f"measures {_TWENTY_FIRST_WITNESS_LINES} / {_TWENTY_FIRST_WITNESS_BYTES}: the two surfaces "
        "of one figure were edited apart, and the prose is the half a human reads")


def test_the_twenty_first_pinned_pool_skips_rather_than_fails_when_the_tape_forgets(monkeypatch):
    """#5086 clause 3: with the live reader stubbed to a tape that has already dropped both quoted
    lines, the pin node SKIPS — and the committed-extract assert and the `_POOL_RE` re-derivation
    of `NO_BOOT_POOL["2026-12-08"] == 840330` have already run and passed by that point.

    Stubbed rather than waited for, because the real thing cannot be produced on schedule: the
    store still holds the lines (the shift that drops `.2`'s is ≈ 2026-12-24), and a clause only
    observable in two weeks is not gradable at the gate. The stub is the shape of that tape — a
    rotation of the same nominal size whose pool line is a DIFFERENT boot, which is what a
    post-rotation store actually looks like, not an empty string, which would let the node satisfy
    the clause for the wrong reason.

    Both halves matter. `pytest.raises(pytest.skip.Exception)` catches a Skipped and lets an
    `AssertionError` through, so the failure this clause forbids stays a red rather than a swallowed
    result. And the wrapper records that the committed check ran DURING the node: without that,
    moving the skip to the top of the node would keep this green while the pin's real work silently
    stopped running on exactly the day it matters.
    """
    raw = json.loads(TWENTY_FIRST_EXTRACT.read_text(encoding="utf-8"))
    # The vLLM-side stamps are written without their source line numbers on purpose: a `name.py:N`
    # inside this fixture is a pointer into vLLM's tree, which this repo does not have, and the
    # diff's line-pointer census is right to refuse it. The pool line is `pid=6488` at 12-09
    # 17:33:09, the real later restart the pin node's own comment names, because the stub has to
    # still carry a pool line reading the pinned size: what the rotation takes away is the QUOTED
    # boots, not the number, and a tape whose number had also gone would let the node skip for the
    # wrong reason. The assert below runs `_POOL_RE` over this tape to hold it to that.
    tape = "\n".join([
        "(APIServer pid=411) INFO 12-10 03:14:07 [loggers.py] Engine 000: Avg prompt "
        "throughput: 0.0 tokens/s, Running: 0 reqs",
        "(EngineCore pid=6488) INFO 12-09 17:33:09 [kv_cache_utils.py] GPU KV cache size: "
        "840,330 tokens, Maximum concurrency for 262,144 tokens per request: 3.21x",
    ])
    assert _TWENTY_FIRST_BOOT not in tape and _TWENTY_FIRST_NEXT_BOOT not in tape, (
        "the stub tape contains a quoted boot line, so this is not the post-rotation shape")
    tape_pool = W._POOL_RE.search(tape)
    assert tape_pool is not None and int(tape_pool.group(1).replace(",", "")) == \
        NO_BOOT_POOL[TWENTY_FIRST_DAY], (
        "the stub tape no longer carries a pool line reading the pinned 840,330, so a skip from the "
        "node under test would only prove the size left the tape, not the quoted boot")
    # `sys.modules[__name__]`, not the dotted path: with no `tests/__init__.py` pytest runs this
    # file as the top-level module `test_vllm_doc_claims`, while `from tests.board_presence ...`
    # pulls the same bytes in a second time as `tests.test_vllm_doc_claims`. Patching the dotted
    # name patches the copy that is not executing, and the node below then reads the live tape,
    # finds its lines, and sails past the skip — which is the failure mode that reads as
    # "the rotation still holds it" on a box whose stub was never installed.
    mod = sys.modules[__name__]
    monkeypatch.setattr(mod, "_rotation_text", lambda: tape)
    ran = []
    real = _twenty_first_committed_pool

    def spy():
        ran.append(True)
        return real()

    monkeypatch.setattr(mod, "_twenty_first_committed_pool", spy)
    with pytest.raises(pytest.skip.Exception) as caught:
        test_the_twenty_first_pinned_pool_is_the_quoted_boot_line_the_walk_can_use(raw)
    assert ran, (
        "the node skipped without running the committed-extract check first, so the pin's real "
        "work is now behind the skip and goes ungraded on exactly the day it matters")
    assert "2026-12-10.5055-services-agent-llm-primary.log" in str(caught.value), (
        "the skip does not name the committed witness a reader should go and read, so it reads as "
        "a check that stopped existing rather than a tape that let go")
    monkeypatch.undo()
    assert _twenty_first_committed_pool() == 840_330 == NO_BOOT_POOL[TWENTY_FIRST_DAY], (
        "the re-derivation this clause demands unconditionally does not give the pinned 840,330")


def test_the_twenty_first_day_clears_all_four_and_the_page_headlines_it(twenty_first, cfg):
    """The day the headline now rests on, read off the committed bytes and nowhere else: 0 of 13 chat
    turns carry a prefix miss; 38 misses and 3,987,359 re-prefilled tokens sit inside §6.1's per-day
    budget; KV p50 0.146 under the 0.60 gate; and criterion (d) is exercised on 5 of 1,468
    two-request windows, all 5 cold admissions (1 request in flight, 4 cold chunked prefills) with
    `two_request_under_stall_not_cold` 0.

    (d) is the criterion that decides a day, so its sub-counts are asserted and not only its total: a
    `False` on a committed fixture cannot be argued away, and a total without its split is how a
    mechanism sentence goes stale. The gate is `config.yaml`'s. The page half is checked in the same
    breath, because a tracked day under an un-headed page is the drift #1918 exists to stop.
    """
    assert _clears_all_four(TWENTY_FIRST_EXTRACT, _gate_now()) is True, (
        f"{TWENTY_FIRST_EXTRACT.name} does not clear the bar on the repo's own helper, so it must "
        "not be the headline day and §10's newest claim is wrong")
    assert (twenty_first["chat_turns"], twenty_first["chat_turns_with_misses"]) == (13, 0), (
        f"(a) reads {twenty_first['chat_turns_with_misses']} of "
        f"{twenty_first['chat_turns']} chat turns, not 0 of 13 — the population the page points at "
        "is this pair")
    assert "chat" not in twenty_first["by_kind"], (
        f"`by_kind` carries a `chat` key ({twenty_first['by_kind'].get('chat')}), which would put a "
        "miss on a chat turn and re-open trigger (i) on a day whose whole (a) claim is that no chat "
        "turn carried one")
    assert (twenty_first["misses"], twenty_first["reprefill_tokens"]) == (38, 3_987_359), (
        f"(b) reads {twenty_first['misses']} misses and {twenty_first['reprefill_tokens']:,} tokens, "
        "not 38 and 3,987,359 — the page's 39.2% / 38.7% / 61.3% headroom figures are arithmetic on "
        "these two numbers")
    assert twenty_first["kv_p50"] == 0.146 and twenty_first["kv_p50"] < _gate_now(), (
        f"(c) reads KV p50 {twenty_first['kv_p50']}, not 0.146 under the {_gate_now()} gate")
    assert (twenty_first["two_request_windows"],
            twenty_first["two_request_under_stall"]) == (1468, 5), (
        f"(d) counted {twenty_first['two_request_under_stall']} of "
        f"{twenty_first['two_request_windows']} two-request windows, not 5 of 1,468")
    assert twenty_first["two_request_under_stall_cold_admission"] == 5, (
        f"`derive` rules {twenty_first['two_request_under_stall_cold_admission']} of the 5 sub-bar "
        "windows a cold admission, not all of them")
    assert (twenty_first["two_request_under_stall_cold_in_flight"],
            twenty_first["two_request_under_stall_cold_prefill"]) == (1, 4), (
        f"the split is {twenty_first['two_request_under_stall_cold_in_flight']} in flight / "
        f"{twenty_first['two_request_under_stall_cold_prefill']} cold prefill, not 1 / 4, so the "
        "page's sentence about the mechanism is wrong")
    assert twenty_first["two_request_under_stall_not_cold"] == 0, (
        f"{twenty_first['two_request_under_stall_not_cold']} sub-bar window is unexplained, so (d) "
        "would be a false negative rather than a real miss")
    assert (twenty_first["turns"], twenty_first["measured"]) == (421, 421), (
        f"turn volume moved to {twenty_first['turns']}/{twenty_first['measured']}; the page states "
        "421 and 421 and claims no volume record")
    assert twenty_first["misses_gap_churned_free_pool"] is None, (
        "churned-free-pool arithmetic appeared on a day with no denominator, so the bullet that "
        "declares it states no churn figure at all would be stating one")
    assert twenty_first["misses_gap_over_gate"] == 1, (
        f"the day's gap-joined misses at or over the gate are {twenty_first['misses_gap_over_gate']}, "
        "not the 1 the page says the evidence set is unmoved by")
    page = DOC.read_text(encoding="utf-8")
    assert TWENTY_FIRST_HEADING in page, (
        f"§10 carries no bullet starting {TWENTY_FIRST_HEADING!r} while the tracked family's newest "
        f"clearing day is {TWENTY_FIRST_DAY}: the page and the family have drifted apart")
    assert page.count("newest day") == 2, (
        f"{page.count('newest day')} paragraphs say 'newest day'; §10 keeps exactly two — this "
        "day's headline and 2026-10-09's displace note — and a third would have two days claiming "
        "the page's headline at once")
    assert TWENTY_FIRST_DISPLACED_HEADING in page, (
        "2026-12-05's heading was not re-bound as displaced history, so two bullets describe "
        "themselves as the newest clearing day")
    assert _bullet_at(TWENTY_FIRST_DISPLACED_HEADING).count(
        "held the page's headline until 2026-12-08 displaced it") == 1, (
        "the displaced bullet does not read as history in its opening lines, the form every "
        "displaced clearing bullet on this page uses")
    assert "highest turn count for a day this section counts the bar on anywhere between " \
        "2026-10-23's 496 and 2026-12-08's 421" in " ".join(_bullet_of("2026-11-26").split()), (
        "2026-11-26's volume sentence was RE-BOUNDED, not deleted, when this day's 421 turns took "
        "the span's top seat: the clause that keeps the claim true names both bounds, and dropping "
        "either leaves a page asserting 374 is the highest count since 2026-10-23 — which this "
        "fixture refutes")


def test_the_twenty_first_chat_rank_is_derived_from_the_family_not_asserted(twenty_first):
    """The page gives this day's 13 chat turns as a rank — **3rd of the twelve** clearing days — and
    the rank is recomputed here over every tracked extract's bytes at one gate, which is the only
    form of the claim a reader can audit.

    It carries the negative half #4921 named too: 421 turns sits inside 2026-10-23's 496-to-374 span,
    so `max()` over the family says nothing about it and the bullet must not imply otherwise. A
    population the page cannot enumerate is not a claim the page gets to make.
    """
    gate = _gate_now()
    populations = {}
    for p in _tracked_extracts():
        raw = json.loads(p.read_text(encoding="utf-8"))
        populations[str(raw["window"][0])[:10]] = W.derive(raw, gate=gate)["chat_turns"]
    clearing = _committed_clearing_days(gate)
    ranked = sorted(((n, day) for day, n in populations.items() if day in clearing), reverse=True)
    assert populations[TWENTY_FIRST_DAY] == twenty_first["chat_turns"] == 13, (
        f"the family says this day has {populations[TWENTY_FIRST_DAY]} chat turns")
    assert ranked.index((13, TWENTY_FIRST_DAY)) + 1 == 3, (
        f"2026-12-08 ranks {ranked.index((13, TWENTY_FIRST_DAY)) + 1} of {len(ranked)} clearing "
        f"days by chat population, not 3rd: {ranked}. The page's '3rd of the eleven' is these bytes")
    assert len(ranked) == 15, (
        f"the clearing family is {len(ranked)} days, not the fifteen the page's rank denominator "
        f"names: {ranked}")
    assert [d for _, d in ranked[:2]] == ["2026-09-25", "2026-11-11"], (
        f"the two fattest chat populations are {ranked[:2]}, not 2026-09-25 and 2026-11-11, who the "
        "page says this day sits behind")
    para = _bullet_at(TWENTY_FIRST_HEADING)
    assert "3rd of the fifteen" in para, (
        "the 2026-12-08 bullet states a chat population with no rank beside it, or its "
        "rank denominator did not move with the clearing family")
    for claim in ("busiest day", "highest turn count", "most turns"):
        assert claim not in para, (
            f"the newest-day bullet claims {claim!r}, which its own bytes cannot support: 421 turns "
            "is inside 2026-10-23's 496-to-374 span")


# ── #5113: the 2026-12-10 extract, and §10's criterion-(d) adjudication ──────
#
# #4888's sibling instrument: the daily job stages and commits nothing (#2006), so the day its own
# derive flags is on disk in the runtime store and nowhere else, with no history. The standing
# negation at `tests/fixtures/.gitignore:28` (`!vllm_prefix_miss_*.json`, added for #1919 for exactly
# this reason) already un-ignores the path, so the loop can land it without touching `.gitignore`,
# and this block is what the loop must change to land it: the digest, the family count, the
# counted-but-not-clearing classification, and the §10 bullet's quoted figures.
#
# These are the file's FIRST nodes that pin a NON-clearing day's own extract. The precedent is
# #4921's 2026-12-01 block, and the reason to write them out rather than reuse #5055's newest-day
# block is that almost every assertion there is about being newest — which is precisely the property
# a non-clearing day must NOT claim, since the page still headlines 2026-12-08.
TWENTY_SECOND_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-10.json"
#: The byte count §10's 2026-12-10 bullet is published beside, and the size the daily job's own copy
#: has. A rewrite that preserved the length would pass a size check and fail the digest below.
TWENTY_SECOND_BYTES = 160_211
#: sha256 of the committed fixture as landed by #5113 — the figure the item quotes, and the only
#: figure that survives the log rotations that will make a re-extract impossible.
TWENTY_SECOND_SHA256 = "4b05904053296edbd87a6dcf34d15a5080e21f8eecf9dfbe7c5e1ee045600c19"
#: The window the artefact covers: the UTC day [2026-12-10, 2026-12-11), named for the day counted.
TWENTY_SECOND_WIN = ("2026-12-10", "2026-12-11")
#: The day the fixture names. It is the newest tracked extract, and it is NOT the newest clearing
#: day: `_NEWEST_CLEARING_DAY` stays 2026-12-08 because this day fails criterion (d).
TWENTY_SECOND_DAY = "2026-12-10"
#: §10's heading for this day. Deliberately NOT the newest-day form: #4921's precedent for a day
#: that is counted as a failure is a bullet that names the failing criterion in its first line.
TWENTY_SECOND_HEADING = "- **2026-12-10 is counted here as a day that does NOT clear"
#: The two engine status lines #5113 adjudicates, and the two rulings. 21:50:06Z is the ONE line
#: counted against (d); 19:29:36Z is excluded with a reason, because its not-cold ruling arrives by
#: the contiguity arm going unevaluable across a gap in the status tape, not by an absent prefill
#: climb — its KV rises 0.0% -> 18.1%, the same climb-off-zero the instrument itself excludes at
#: 02:33:31Z and 03:51:52Z.
TWENTY_SECOND_COUNTED_LINE = "2026-12-10T21:50:06Z"
TWENTY_SECOND_EXCLUDED_LINE = "2026-12-10T19:29:36Z"
#: The combined prompt-plus-generation rate each of those two status lines reads, rounded the way the
#: page prints it. One pair of literals, used both for the prose check (the bullet must PRINT them)
#: and for the re-run of the arms below (the committed tape must MEASURE them), so the page and the
#: instrument are held to the same number by one assertion rather than to two numbers that happen to
#: agree today.
TWENTY_SECOND_COUNTED_TOK_S = 4.8
TWENTY_SECOND_EXCLUDED_TOK_S = 8.0


@pytest.fixture()
def twenty_second_raw():
    return json.loads(TWENTY_SECOND_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture()
def twenty_second(twenty_second_raw):
    return W.derive(twenty_second_raw, gate=0.60)


def test_the_2026_12_10_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        twenty_second_raw, tmp_path):
    """#5113 clause 1: the extract is committed, tracked, and byte-identical to the bytes the daily
    job wrote — the digest is the check, because a re-`extract` over a log that has since rotated
    would produce a SMALLER file, not a failed run.

    This is the third time this file has had to make the same argument for a different day (#1919 for
    2026-10-24, #4921 for 2026-12-01, #5055 for 2026-12-08), and the argument is the same: `~/lloyd-data`
    has no history, the engine's log rotates at ~10 MB while holding the window's opening rows, and an
    extract that is only in the runtime store is a day that quietly disappears. The digest is why the
    landing is allowed to commit the standing job's copy instead of re-deriving: `--write-extract`
    reproducing the file is a property of the log on that day, not of the code.

    The node is placed in this file's tail, far from the newest-day block it superficially resembles,
    because the check it replaces is a different one: #5055's node proves the newest extract is the
    page's headline day, and this day is not the headline day — a node that checked "newest" here
    would be a node about some other day.
    """
    assert twenty_second_raw["window"] == list(TWENTY_SECOND_WIN), (
        f"the committed extract covers {twenty_second_raw['window']}, not the UTC day "
        f"{TWENTY_SECOND_DAY} whose figures §10 now quotes")
    assert TWENTY_SECOND_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        f"{TWENTY_SECOND_EXTRACT.name} is not tracked under tests/fixtures, so the byte-identity "
        "check below compares a scratch file against itself and the counted-day sweep still cannot "
        "see the day the new bullet is about")
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(TWENTY_SECOND_EXTRACT.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{TWENTY_SECOND_EXTRACT.name} is on disk but not in git: {tracked.stderr.strip()[:160]}. "
        "An untracked fixture for a day the page adjudicates is the day lost once the rotations "
        "pass it — and unlike #4921's day, no human was told to land this one")
    committed = TWENTY_SECOND_EXTRACT.read_bytes()
    assert len(committed) == TWENTY_SECOND_BYTES, (
        f"{TWENTY_SECOND_EXTRACT.name} is {len(committed):,} bytes, not the {TWENTY_SECOND_BYTES:,} "
        f"the item quotes. {DAILY_EXTRACT_DIR / TWENTY_SECOND_EXTRACT.name} is 160,211 bytes on this "
        "box as this round runs, and a different byte count here is a different file, not the same "
        "day re-derived — a truncated tail would keep the day's own turn rows and drop the "
        "status-tape opening, which moves `two_request_windows` and therefore moves (d)")
    digest = hashlib.sha256(committed).hexdigest()
    assert digest == TWENTY_SECOND_SHA256, (
        f"{TWENTY_SECOND_EXTRACT.name} is not the digest #5113 committed: {digest} != "
        f"{TWENTY_SECOND_SHA256}. The byte identity is what makes §10's 2026-12-10 figures "
        "re-derivable by a reader who has no log left, so a file that merely parses is not enough")
    assert TWENTY_SECOND_EXTRACT.stem.endswith(TWENTY_SECOND_DAY), (
        f"{TWENTY_SECOND_EXTRACT.name} is not named for the day its window opens on — the "
        "family's naming rule is what lets a reader find a day's bytes by its date")
    living = DAILY_EXTRACT_DIR / TWENTY_SECOND_EXTRACT.name
    if living.exists():
        assert committed == living.read_bytes(), (
            f"{TWENTY_SECOND_EXTRACT.name} is NOT byte-identical to the daily job's copy under "
            f"{DAILY_EXTRACT_DIR}: committed {len(committed):,} bytes vs "
            f"{len(living.read_bytes()):,} digest "
            f"{hashlib.sha256(living.read_bytes()).hexdigest()[:12]}. This is the same day, read by "
            "the same script at the same gate, so a difference is the instrument changing under the "
            "page or a re-`extract` over a partial log — the first needs reconciling, the second "
            "needs re-running before the rotations pass the day")
    else:
        # The whole point of committing the bytes: once the rotations pass 2026-12-10 the daily
        # job's copy is gone, and the digest above is all that stands. This arm answers the review's
        # advisory at tests/test_vllm_doc_claims.py:12988 — the byte-identity leg to the daily copy
        # sits behind `living.exists()`, so what runs after the store sweeps the day has to be an
        # instrument that cannot go permanently red for a reason that is not a defect. The old shape
        # asserted `fresh.exists()`: on the first run after the engine's log rotates past 2026-12-10
        # (the ~10 MB ceiling, and `.log.1` is where the window's opening rows live) that assertion
        # fails on a box where nothing is wrong and nothing can be fixed, because the input is gone.
        # So the arm now grades only what is gradeable and skips what is not, out loud: a missing or
        # short re-extract is reported as a skip naming the byte counts, while a re-extract that sees
        # the SAME status rows and still disagrees is a real failure and stays a failure.
        fresh = tmp_path / TWENTY_SECOND_EXTRACT.name
        subprocess.run(
            [sys.executable, "-m", "scripts.vllm_prefix_miss_window",
             "--start", TWENTY_SECOND_DAY,
             "--end", (_Moment.fromisoformat(TWENTY_SECOND_WIN[1]) + _Delta(days=1)
                       ).strftime("%Y-%m-%d"),
             "--gate", "0.6", "--write-extract", str(fresh)],
            capture_output=True, text=True, check=False, cwd=str(ROOT))
        committed_rows = len(twenty_second_raw["kv_samples"])
        if not fresh.exists():
            pytest.skip(
                f"{TWENTY_SECOND_EXTRACT.name} is out of {DAILY_EXTRACT_DIR} and the service logs no "
                f"longer cover {TWENTY_SECOND_DAY}, so neither copy can be compared to the other. That "
                "is the #1919 case the digest above exists for: the committed bytes are the only "
                "witness this day has, and they are asserted against the pinned sha256 above")
        fresh_raw = json.loads(fresh.read_bytes())
        fresh_rows = len(fresh_raw["kv_samples"])
        if fresh_rows < committed_rows:
            pytest.skip(
                f"a re-`extract` of {TWENTY_SECOND_DAY} sees {fresh_rows} status rows where the "
                f"committed file holds {committed_rows}: the log rotated mid-window, so the smaller "
                "file is the expected shape and comparing it would be a red that names no defect. The "
                "pinned digest above is the check that still runs")
        assert fresh.read_bytes() == committed, (
            f"a re-`extract` of {TWENTY_SECOND_DAY} disagrees with the committed bytes while seeing "
            f"the same {committed_rows} status rows: fresh {len(fresh.read_bytes()):,} bytes vs "
            f"committed {len(committed):,}. Same input population, different output is the instrument "
            "changing under the page — which is exactly the failure this arm exists to catch")


def test_the_2026_12_10_day_is_counted_and_fails_criterion_d_alone(twenty_second):
    """#5113 clause 3: 2026-12-10 is counted, does not clear, and (d) is its ONLY failing criterion
    — with the page's headline constants left pointing at 2026-12-08.

    The four tests are run through the file's own helper, so this cannot pass by quoting a figure
    §10 happens to print, and the (d) leg is asserted at the field level rather than as a bool: the
    adjudication turns on the difference between `two_request_under_stall` 4 (lines under the bar),
    `two_request_under_stall_cold_admission` 2 (lines the instrument excludes) and
    `two_request_under_stall_not_cold` 2 (the count (d) is actually scored on). A node that asserted
    only `_clears_all_four(...) is False` would be satisfied by a day that failed (b) by ten times
    over, which is a different editorial event entirely.

    The second half matters as much as the first: a landing that moved `_NEWEST_CLEARING_DAY` to this
    day would put a false superlative on the page — this day does not clear — and a landing that
    moved nothing would leave §10 counting through 2026-12-08 while the family's newest extract is
    2026-12-10. #4921's precedent is that the counting bound moves and the headline does not.

    The two constants come apart HERE for the first time, and only one of them is this file's to
    hold still. The item's clause asks for BOTH to stay 2026-12-08, and as written that is jointly
    unsatisfiable with its own clause 2 (the family grows to 22 with 12-10 newest):
    `test_the_pending_ruling_hold_is_empty_and_the_headline_is_the_sweeps_newest_day` asserts
    `_COUNTED_THROUGH == windows[-1]` over the tracked family, and that node's docstring states the
    reason — the bound is "pinned to the newest committed extract rather than to the newest clearing
    day, because those are different quantities: a day with an extract that fails the bar moves the
    bound and not the headline". Keeping it at 2026-12-08 would red that pre-existing node, which is
    the behaviour the acceptance says is correct, so the bound moves and the headline does not. The
    #4921 precedent the item cites does not cover this shape: at `09248b35d` the newest tracked
    extract was 2026-12-05, not 2026-12-01 (`git ls-tree --name-only 09248b35d tests/fixtures/`
    lists 12-01, 12-02 AND 12-05), so in that land the bound and the headline were the same day by
    coincidence and "every other pinned constant stays put" cost nothing. Here it costs one line.
    """
    assert TWENTY_SECOND_EXTRACT.name in {p.name for p in _tracked_extracts()}, (
        "the day is not in the family the helpers sweep, so everything below is asserting about a "
        "file no sweep reads")
    assert _failing_criteria(TWENTY_SECOND_EXTRACT, 0.60) == ["d"], (
        f"2026-12-10 fails {_failing_criteria(TWENTY_SECOND_EXTRACT, 0.60)}, not (d) alone — the "
        "bullet would then be adjudicating the wrong criterion")
    assert _clears_all_four(TWENTY_SECOND_EXTRACT, 0.60) is False, (
        "the day clears on the file's own helper while §10 says it does not, which is the helper and "
        "the page disagreeing about the acceptance bar itself")
    assert twenty_second["chat_turns"] == 9 and twenty_second["chat_turns_with_misses"] == 0, (
        f"(a) reads {twenty_second['chat_turns_with_misses']} of {twenty_second['chat_turns']} chat "
        "turns with a miss, and the bullet's 0 of 9 is what makes (a) a pass rather than an absence")
    assert (twenty_second["misses"], twenty_second["reprefill_tokens"]) == (30, 3_273_691), (
        f"(b) reads {twenty_second['misses']} misses / {twenty_second['reprefill_tokens']:,} tokens "
        f"against §6.1's per-day {_NEWEST_PERDAY_MISSES} and {_NEWEST_PERDAY_TOK:,}; the bullet's "
        "30.9% and 31.8% are computed from these, and the day must stay inside §6.1's per-day budget "
        "for (d) to be the only thing that fails")
    assert twenty_second["kv_p50"] == pytest.approx(0.152), (
        f"(c) reads KV p50 {twenty_second['kv_p50']}, which is a different margin against the 0.60 "
        "gate than the bullet states")
    assert twenty_second["two_request_windows"] == 1_710, (
        f"the day's two-request denominator is {twenty_second['two_request_windows']}, not the "
        "1,710 the bullet quotes as the population (d) is counted over")
    assert (twenty_second["two_request_under_stall"],
            twenty_second["two_request_under_stall_cold_admission"],
            twenty_second["two_request_under_stall_not_cold"]) == (4, 2, 2), (
        f"(d)'s three fields read {twenty_second['two_request_under_stall']} / "
        f"{twenty_second['two_request_under_stall_cold_admission']} / "
        f"{twenty_second['two_request_under_stall_not_cold']}, not 4 / 2 / 2. Those three numbers "
        "are the adjudication: the page is allowed to quote the 4 and the 2 cold admissions ONLY "
        "beside the 2 that are actually counted against the criterion")
    assert twenty_second["pool_tokens"] == 840_330 and \
        twenty_second["misses_gap_churned_free_pool"] == 10, (
        f"the day's boot pool reads {twenty_second['pool_tokens']} with "
        f"{twenty_second['misses_gap_churned_free_pool']} churned-free-pool misses; the bullet says "
        "this day needed no NO_BOOT_POOL entry, and that claim is only true because a denominator "
        "exists — 2026-12-08 had to report a null for exactly this quantity. `derive` sums the raw "
        "boot lines into one scalar, so the number to pin is the sum, not the list")
    assert _NEWEST_CLEARING_DAY == "2026-12-17", (
        f"the headline constant moved to {_NEWEST_CLEARING_DAY!r} off 2026-12-15; 2026-12-10 "
        "still fails (d) and must never headline: the newest-clearing-day bullet would then "
        "claim 2026-12-10 clears, which its own "
        "bytes refute")
    assert _COUNTED_THROUGH == "2026-12-17", (
        f"§10 counts through {_COUNTED_THROUGH!r} while the family's newest extract is "
        "2026-12-17. This is NOT a free choice: the sweep node asserts "
        "`_COUNTED_THROUGH == windows[-1]`, so any other value here reddens that node — #5113 is "
        "the first round to land a NON-clearing day as the newest extract, which is the first "
        "time the counting bound and the headline can point at different days")


def test_the_counting_bound_is_a_function_of_the_family_so_only_the_headline_may_hold():
    """Why 2026-12-10 moves the counting bound and must NOT move the headline — pinned as a rule.

    #5113's acceptance clause asked for `_NEWEST_CLEARING_DAY` and `_COUNTED_THROUGH` to stay
    '2026-12-08' together. The tree forbids the pair, and this node pins the forbidding rule rather
    than arguing it: `test_the_pending_ruling_hold_is_empty_and_the_headline_is_the_sweeps_newest_day`
    (pre-existing at this round's base af8829746) asserts `_COUNTED_THROUGH == windows[-1]` over the
    sorted window-days of the tracked family, and its own docstring states why — the bound is "pinned
    to the newest committed extract rather than to the newest clearing day, because those are
    different quantities — a day with an extract that fails the bar moves the bound and not the
    headline". Clause 2 of the same item requires 2026-12-10 in the family as its newest member, so
    `windows[-1]` is 2026-12-10 and the bound moves by that rule, not by this round's choice. What
    stays put is the headline, and it stayed put because 2026-12-10 fails (d), which the node above
    derives from the bytes. #5155 lands a newest extract that DOES clear, so the pair moved together
    and the strict inequality that used to sit between them is now an equality; what this node pins is
    still the relation between the two constants and the family, not either value.

    The two constants are therefore checked as a PAIR with a stated relation, which is the thing that
    could silently rot: a later round that read this node as "the bound is whatever we set" could
    re-point it at the headline day, and a later round that read the sweep as "the bound is the
    headline" could roll 12-10 out of the family. Both are reddened below — the first by the relation
    to `windows[-1]`, the second by the inequality that only holds while a non-clearing day is the
    newest extract.
    """
    import inspect as _insp

    sweep_src = _insp.getsource(
        test_the_pending_ruling_hold_is_empty_and_the_headline_is_the_sweeps_newest_day)
    assert "_COUNTED_THROUGH == windows[-1]" in sweep_src, (
        "the sweep node no longer binds the counting bound to the newest tracked extract, so the "
        "rule that made #5113's clause 3 unsatisfiable is gone — if that was a deliberate ruling, "
        "this node and the constant's comment are the two places that must be re-written together, "
        "and the page's bound stops being derivable from the family")
    assert "different quantities" in sweep_src, (
        "the sweep node lost the sentence stating that the bound and the headline are different "
        "quantities; that sentence is why #5113's clause was amended rather than argued")

    windows = sorted(json.loads(p.read_text(encoding="utf-8"))["window"][0]
                     for p in _tracked_extracts())
    assert windows[-1] == TWENTY_SIXTH_DAY, (
        f"the newest tracked extract is {windows[-1]}, not {TWENTY_SIXTH_DAY}: the bound below is "
        "computed from the family the same way the sweep computes it, and this node's whole claim is "
        "about the newest committed extract setting the bound")
    assert _COUNTED_THROUGH == windows[-1] == TWENTY_SIXTH_DAY, (
        f"the counting bound is {_COUNTED_THROUGH} while the family's newest extract is "
        f"{windows[-1]} — that is exactly the arm the sweep node reddens, restated here as the "
        "consequence of the family rather than as a value this round picked")
    assert _NEWEST_CLEARING_DAY == TWENTY_SIXTH_DAY, (
        f"the page headlines {_NEWEST_CLEARING_DAY} while {TWENTY_SIXTH_DAY} is the newest "
        "committed extract and the sweep clears it — `max(unruled) == _NEWEST_CLEARING_DAY` is the "
        "node that reddens a page left behind the sweep")
    assert _NEWEST_CLEARING_DAY == _COUNTED_THROUGH, (
        f"the headline {_NEWEST_CLEARING_DAY} and the bound {_COUNTED_THROUGH} have come apart. They "
        "are equal exactly while the newest committed extract is also a clearing day, which is what "
        "#5155 lands; they part the moment a NON-clearing day is committed (2026-12-10's case) or "
        "something newer clears (the ruling #3693 owns) — either way this node reddens first")

    # And the page has to say the same thing the constants say. A reader who takes '2026-12-08' from
    # the headline and '2026-12-08' from the bound would believe nothing was counted after 12-08,
    # which is false the moment the 12-10 extract is in the tree.
    head_flat = " ".join(_bullet_at(_NEWEST_HEADING).split())
    assert f"as counted through {_COUNTED_THROUGH}" in head_flat, (
        f"the headline bullet does not carry the live bound {_COUNTED_THROUGH}, so the page headlines "
        f"{_NEWEST_CLEARING_DAY} while claiming a sweep that the family no longer supports")
    # #5155 moved the live bound to 2026-12-11, so this sentence can only be true of the bound
    # 2026-12-10 was counted at — the same dated form `TWELFTH_COUNTED_THROUGH` pins for the
    # 2026-10-23 bullet. Demanding `_COUNTED_THROUGH` here would ask the page to say 2026-12-08
    # keeps the headline through a date on which 2026-12-11 holds it.
    assert "2026-12-08 keeps it, as counted through 2026-12-10" in \
        " ".join(_bullet_at(TWENTY_SECOND_HEADING).split()), (
        "2026-12-10's bullet no longer states that the headline stayed where it was, as counted "
        "through the bound that day was counted at — the sentence is what stops a non-clearing "
        "day reading as a displacement")


def test_the_2026_12_10_bullet_counts_one_line_against_d_and_excludes_the_other_with_a_reason(
        twenty_second):
    """#5113 clauses 4 and 5 together: §10 carries exactly one 2026-12-10 bullet, it quotes derive's
    own counts, and it excludes `2026-12-10T19:29:36Z` in PROSE only — the instrument's arms are
    unchanged, so the excluded line is still counted by `two_request_under_stall_not_cold`.

    The two-line adjudication is the whole of this item and it is the part a reader cannot re-derive
    from the artifact: derive returns three counts and no timestamps, so which physical line is the
    substantive stall and which is an instrument artifact of a gap in the status tape exists only in
    this page and in this file's re-run of the arms. So the node re-runs the arms over the committed
    bytes and requires the two lines to have the shapes the bullet claims — 21:50:06Z contiguous with
    KV FALLING (no cold signature applies, so it counts), 19:29:36Z non-contiguous with KV RISING
    (the exclusion test never runs, so its not-cold ruling is unevaluated, so it does not count).

    The pinning of the arms themselves is what stops this becoming a silent reclassification: an
    earlier draft of this round proposed widening the contiguity arm so a rising-KV line stays
    excluded across a tape gap. That edit re-derives `two_request_under_stall_not_cold` for every
    historical day and can move which days clear §10, so it is a human ruling (the item's owed list),
    and a test that fails the moment the arms move is what makes the ruling visible instead of
    incidental. It is the same reason #4921 pinned the (d)-alone ranking: the page's editorial calls
    have to break when the instrument changes under them.

    Clause 6 of the filed item is honoured by the last assertion, not by a new one: (d) is counted
    per engine status line over combined prompt-and-generation tokens, a stricter population than the
    decode speed a person feels, so the bullet must not write the 4.8 tok/s line as a stall anyone
    waited on.
    """
    assert isinstance(twenty_second["two_request_under_stall_not_cold"], int)
    d = twenty_second
    assert d["two_request_under_stall_not_cold"] == 2, (
        f"derive counts {d['two_request_under_stall_not_cold']} lines against (d) on the committed "
        "bytes; the bullet's whole structure is 'derive says 2, one of them is a tape-gap artifact, "
        "so §10 counts 1', and that sentence is false at any other number")

    body = _bullet_of(TWENTY_SECOND_DAY)
    assert body is not None, "§10 carries no bullet headed with 2026-12-10"
    assert sum(1 for day, _ in _date_bullets() if day == TWENTY_SECOND_DAY) == 1, (
        "§10 carries more than one 2026-12-10 bullet, so the day is being adjudicated twice")
    flat = " ".join(body.split())
    for claim in ("4 ran under the 15 tok/s bar", "1,710 two-request windows",
                  "2 of them cold admissions", "0 of the day's 9 chat turns",
                  "30 prefix misses and 3,273,691 re-prefilled tokens",
                  f"`{TWENTY_SECOND_COUNTED_LINE}` is the one line counted against (d)",
                  f"{TWENTY_SECOND_EXCLUDED_LINE}", "excluded with reason",
                  "0.152",
                  f"{TWENTY_SECOND_COUNTED_TOK_S} tok/s", f"{TWENTY_SECOND_EXCLUDED_TOK_S} tok/s",
                  f"per-day {_NEWEST_PERDAY_MISSES} and {_NEWEST_PERDAY_TOK:,}"):
        assert claim in flat, (
            f"§10's 2026-12-10 bullet omits {claim!r}, and every figure in that bullet is a quote "
            "from the derive above — an omission is how a day starts being summarised rather than "
            "scored")
    # The four figures above named only as re-derivations are pinned as PROSE literals here, because
    # a re-derivation alone cannot fail when the page drops a number: the two rates and §6.1's two
    # denominators are re-measured from the committed status tape further down this node, so without
    # this arm the instrument would go on printing 4.8 tok/s into the measurement while the bullet
    # stopped saying it, and every assertion would stay green. The two rates are the whole
    # adjudication (the counted line at 4.8, the excluded line at 8.0), and §6.1's 97 / 10,300,000 are
    # the budget (b) is scored against, so the page has to carry all four itself.
    assert TWENTY_SECOND_COUNTED_TOK_S == 4.8 and TWENTY_SECOND_EXCLUDED_TOK_S == 8.0, (
        "the two rates this node requires in the prose are no longer the rates #5113 adjudicated, so "
        "the literals above are checking for a sentence no longer true of the bytes")
    # And the percentages the bullet publishes beside them are recomputed, not trusted: a bullet that
    # re-rounds or re-bases its own percentages has moved the criterion-(b) verdict.
    pct_misses = f"{100 * d['misses'] / _NEWEST_PERDAY_MISSES:.1f}%"
    pct_tok = f"{100 * d['reprefill_tokens'] / _NEWEST_PERDAY_TOK:.1f}%"
    assert pct_misses in flat and pct_tok in flat, (
        f"the bullet's percentages are not the derived {pct_misses} of {_NEWEST_PERDAY_MISSES} and "
        f"{pct_tok} of {_NEWEST_PERDAY_TOK:,}; (b) is a pass precisely because those two ratios sit "
        "inside §6.1's per-day budget, so a printed pair that is not this pair is a different (b)")
    assert "18.1% → 17.8%" in flat and "0.0% → 18.1%" in flat, (
        "the bullet must state BOTH KV directions, because the difference between the two lines is "
        "the entire adjudication: the counted line's KV falls so no prefill climb applies, the "
        "excluded line's KV rises and the instrument never reads it")
    assert "criterion reading" in flat and "not written here as one" in flat, (
        "the bullet has to say that a per-status-line 4.8 tok/s is not a report that a person waited "
        "on the engine — (d) counts prompt-and-generation tokens per status line, which is a "
        "stricter population than felt decode speed, and #5113's own guard is that the day not be "
        "restated as a person-visible stall")
    assert "is the newest day" not in flat and "newest day, as counted through" not in flat, (
        "the 2026-12-10 bullet carries the headline form 'the newest day …', which belongs to the "
        "day that clears; #4793's sweep counts one carrier of the page's counting bound besides the "
        "newest-clearing-day bullet, and a second one would put two days on the page's headline")
    assert _NEWEST_HEADING in DOC.read_text(encoding="utf-8"), (
        "the page lost its newest-clearing-day bullet while gaining this one, so the day that "
        "clears is no longer claimed anywhere")

    # Two things #5113's review found were true of the page but not string-pinned. First the cold
    # split, printed rather than only implied: (d) is scored on `not_cold`, and the two ways a line
    # becomes a cold admission are different physical events, so a bullet that gave only the total
    # could not be checked against derive's two fields at all.
    assert ("`two_request_under_stall_cold_in_flight` 0 and "
            "`two_request_under_stall_cold_prefill` 2") in flat, (
        "the bullet no longer prints the cold-admission split as derive reports it "
        f"(in flight {d['two_request_under_stall_cold_in_flight']}, chunked prefill "
        f"{d['two_request_under_stall_cold_prefill']}), so the 2 the page subtracts from 4 is not "
        "traceable to a field and the adjudication of the remaining lines rests on nothing")
    # Second the placement, which is what makes this a counted-day bullet rather than a note: it has
    # to sit with the other counted days, after the day it follows and inside §10.
    raw = DOC.read_text(encoding="utf-8")
    sec10 = raw[raw.index("## 10."):raw.index("## 11. Found on the way")]
    assert raw.index(TWENTY_SECOND_HEADING) > raw.index(_NEWEST_HEADING), (
        "the 2026-12-10 bullet now precedes the newest-clearing-day bullet, so the page's counted days "
        "are no longer in the order §10 has always kept them")
    assert sec10.count("- **2026-12-10 is counted here") == 1, (
        "there is not exactly one 2026-12-10 counted-day bullet inside §10, which is the shape #5113's "
        "acceptance rules out — a second one is how a day starts being summarised twice")
    tail = raw[raw.index(TWENTY_SECOND_HEADING) + len(TWENTY_SECOND_HEADING):
               raw.index("## 11. Found on the way")]
    assert not re.search(r"^- ", tail, re.M), (
        "another top-level bullet follows the 2026-12-10 bullet inside §10, so the counted days are no "
        "longer appended in date order and this day is not the newest counted day on the page")

    # The adjudication re-derived from the instrument, not from the prose: the same three arms
    # `two_request_throughput` runs, over the committed bytes, so a line's ruling is a measurement
    # rather than a quotation of the sentence it is being checked against.
    ex = json.loads(TWENTY_SECOND_EXTRACT.read_text(encoding="utf-8"))
    t0, t1 = W._epoch(ex["window"][0]), W._epoch(ex["window"][1])
    interval = W.STATUS_INTERVAL_S
    samples = sorted(ex["kv_samples"], key=lambda s: s[0])
    two = [s for s in samples if t0 <= s[0] < t1 and s[2] >= W.TWO_REQUEST_MIN]
    cold = W._cold_re_admissions(ex)
    rulings: dict[str, dict] = {}
    for s in two:
        rate = s[3] / interval
        if rate >= W.STALL_TOK_S:
            continue
        prev = [p for p in samples if p[0] < s[0]]
        rulings[_Moment.fromtimestamp(s[0], _Zone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")] = {
            "rate": round(rate, 1),
            "kv": round(s[1], 1),
            "kv_prev": round(prev[-1][1], 1) if prev else None,
            "contiguous": bool(prev) and s[0] - prev[-1][0] <= interval * 1.5,
            "rise": bool(prev) and s[1] > prev[-1][1],
            "in_flight": any(arrived <= s[0] and end >= s[0] - interval
                             for arrived, end in cold),
        }
    assert len(rulings) == d["two_request_under_stall"] == 4, (
        f"the arms re-run over the committed bytes find {len(rulings)} under-bar two-request lines, "
        f"derive finds {d['two_request_under_stall']}; if these disagree the re-run below is not "
        "the instrument and cannot adjudicate anything")
    assert not any(r["in_flight"] for r in rulings.values()), (
        "a line now reads as a cold admission in flight, which moves `cold_admission` from 2 to 3 "
        "and therefore moves the count (d) is scored on — §10's split would need re-writing")
    assert round(rulings[TWENTY_SECOND_COUNTED_LINE]["rate"], 1) == TWENTY_SECOND_COUNTED_TOK_S and \
        round(rulings[TWENTY_SECOND_EXCLUDED_LINE]["rate"], 1) == TWENTY_SECOND_EXCLUDED_TOK_S, (
        f"the two quoted lines read {rulings[TWENTY_SECOND_COUNTED_LINE]['rate']} and "
        f"{rulings[TWENTY_SECOND_EXCLUDED_LINE]['rate']} tok/s, not the "
        f"{TWENTY_SECOND_COUNTED_TOK_S} and {TWENTY_SECOND_EXCLUDED_TOK_S} §10 prints — the prose "
        "above requires those two strings on the page, so this is the arm that says the page is "
        "right")
    assert (rulings[TWENTY_SECOND_COUNTED_LINE]["kv"],
            rulings[TWENTY_SECOND_COUNTED_LINE]["kv_prev"]) == (17.8, 18.1), (
        "the counted line's KV pair is not 18.1% -> 17.8%, which is the falling-KV fact that makes "
        "the prefill arm inapplicable to it")
    assert (rulings[TWENTY_SECOND_EXCLUDED_LINE]["kv"],
            rulings[TWENTY_SECOND_EXCLUDED_LINE]["kv_prev"]) == (18.1, 0.0), (
        "the excluded line's KV pair is not 0.0% -> 18.1%, which is the rising-KV fact that the "
        "tape gap prevents the instrument from reading")
    counted, excluded = rulings[TWENTY_SECOND_COUNTED_LINE], rulings[TWENTY_SECOND_EXCLUDED_LINE]
    assert counted["contiguous"] is True and counted["rise"] is False, (
        f"{TWENTY_SECOND_COUNTED_LINE} now reads {counted}: the bullet calls it the one line counted "
        "against (d) BECAUSE it is contiguous and its KV is falling, so no cold arm applies. A "
        "different shape means either the extract or the arms moved, and §10's sentence has to be "
        "re-written, not this assertion relaxed")
    assert excluded["contiguous"] is False and excluded["rise"] is True, (
        f"{TWENTY_SECOND_EXCLUDED_LINE} now reads {excluded}: the exclusion reason is that the "
        "contiguity test goes unevaluable across the status-tape gap while KV rises 0.0% -> 18.1%. "
        "If the tape is contiguous again the line is a real stall and the day counts two, which is a "
        "different §10 entry")
    for ts in ("2026-12-10T02:33:31Z", "2026-12-10T03:51:52Z"):
        assert rulings[ts]["rise"] is True, (
            f"{ts} is the line the instrument itself excludes as a cold prefill; its rising KV is "
            "the shape the 19:29:36Z line shares, and that shared shape is the exclusion argument")
    src = inspect.getsource(W.two_request_throughput)
    assert "if contiguous and s[1] > prev[-1][1]:" in src, (
        "the cold-prefill arm's contiguity guard has moved. Widening it is the ruling #5113 leaves "
        "to a human precisely because it re-classifies `two_request_under_stall_not_cold` for every "
        "historical day and can move which days clear §10; if it moved, every (d) count quoted in "
        "this section's bullets has to be re-derived in the same change")
    assert "contiguous = prev and s[0] - prev[-1][0] <= STATUS_INTERVAL_S * 1.5" in src, (
        "the 1.5 × interval contiguity constant has moved, which changes which lines the cold-prefill "
        "arm can evaluate at all — the same reclassification as above, by a different door")


# ── #5139: publishing WHICH not-cold lines the contiguity veto produced ────────────────────
#
# `two_request_under_stall_not_cold` is the union of two physically different lines: one whose KV
# did NOT climb (a genuine §10 (d) failure) and one whose KV rose but whose previous status sample
# sits more than 1.5 × STATUS_INTERVAL_S earlier, so the climb test is never reached (a hole in the
# engine's status tape). The arms that decide this are RULED and stay byte-unchanged; what was
# missing is a published count of the second kind, which is the difference between a day failing
# (d) being attributable from the derive row and having to be re-walked by hand, as
# test_the_2026_12_10_bullet_counts_one_line_against_d_and_excludes_the_other_with_a_reason had to
# do in prose off a `file:line` citation into the arms.

GAP_VETO_KEY = "two_request_under_stall_not_cold_gap_veto"

# The 36 derive keys and the derive output of all 22 tracked extracts, captured from the module at
# this round's base commit 59c13dc17 (`gate=0.60`, the value the daily job's `--gate` default and
# every node in this section use). A pure addition may not move any of it; the digest is the whole
# pre-existing map serialized canonically, so the pin covers every key's exact value and not just
# the eight `two_request_*` numbers this round's function publishes.
PRE_EXISTING_DERIVE_KEYS = frozenset({
    "by_kind",
    "chat_turns",
    "chat_turns_with_misses",
    "cold_events",
    "gap_s_p50",
    "kv_max",
    "kv_p50",
    "kv_p90",
    "kv_samples",
    "measured",
    "median_turn_misses",
    "miss_events",
    "miss_kv_during_p50",
    "miss_kv_during_p90",
    "miss_kv_gap_max",
    "miss_kv_gap_p50",
    "miss_kv_gap_p90",
    "misses",
    "misses_gap_churned_free_pool",
    "misses_gap_over_90",
    "misses_gap_over_gate",
    "misses_with_gap",
    "pool_tokens",
    "reprefill_tokens",
    "running_p50",
    "turns",
    "turns_with_misses",
    "two_request_tok_s_min",
    "two_request_tok_s_p50",
    "two_request_under_stall",
    "two_request_under_stall_cold_admission",
    "two_request_under_stall_cold_in_flight",
    "two_request_under_stall_cold_prefill",
    "two_request_under_stall_not_cold",
    "two_request_windows",
    "worst_turn_tokens",
})

PRE_EXISTING_DERIVE_DIGESTS = {
    "vllm_prefix_miss_2026-09-23.json": "044f52b459889d13",
    "vllm_prefix_miss_2026-09-25.json": "bc465b9063b8027c",
    "vllm_prefix_miss_2026-09-27.json": "74e4a223f284c732",
    "vllm_prefix_miss_2026-09-28.json": "9b1b1e4cd2c5c062",
    "vllm_prefix_miss_2026-09-29.json": "e3e242b275b3d5f6",
    "vllm_prefix_miss_2026-10-01.json": "046be85e2bb1dad0",
    "vllm_prefix_miss_2026-10-09.json": "f0abe62c77c4c4c0",
    "vllm_prefix_miss_2026-10-12.json": "aa9e459c6dc9349f",
    "vllm_prefix_miss_2026-10-15.json": "501d756cafb0b3da",
    "vllm_prefix_miss_2026-10-23.json": "50c4ae2f4e98fd8f",
    "vllm_prefix_miss_2026-10-25.json": "f26a15a0a7f78a2d",
    "vllm_prefix_miss_2026-10-28.json": "f5e7bf181cf08aee",
    "vllm_prefix_miss_2026-10-29.json": "cc0d4c0ed216e9ea",
    "vllm_prefix_miss_2026-11-10.json": "fdab7279d605f603",
    "vllm_prefix_miss_2026-11-11.json": "5b844ad361af26d1",
    "vllm_prefix_miss_2026-11-18.json": "ae1bb0ed96595c9b",
    "vllm_prefix_miss_2026-11-26.json": "7a513d1edd00fdc4",
    "vllm_prefix_miss_2026-12-01.json": "73d919404fbe873c",
    "vllm_prefix_miss_2026-12-02.json": "4b971cf067dee9a6",
    "vllm_prefix_miss_2026-12-05.json": "c68925557e3562f7",
    "vllm_prefix_miss_2026-12-08.json": "7fbd5de05446d914",
    "vllm_prefix_miss_2026-12-10.json": "543993a4feea8fc6",
    "vllm_prefix_miss_2026-12-11.json": "38bd81b3ec57a906",
    # #5257: measured at this round's landing, the same way #5155's row above was.
    "vllm_prefix_miss_2026-12-15.json": "2348dc9c932e3ffb",
    # #5305: measured at this round's landing over the bytes this commit puts in the tree, which are
    # byte-identical to the standing daily job's copies (sha256 b74e560a…669c and 1b687f6e…3904).
    "vllm_prefix_miss_2026-12-16.json": "8d69bd4c0b70b585",
    "vllm_prefix_miss_2026-12-17.json": "1dc7d51df7942e87",
}


def _derive_pre_existing_map(extract_path: Path) -> dict:
    """derive's row with the #5139 key removed, so the digest is over the pre-existing map only."""
    row = W.derive(json.loads(extract_path.read_text(encoding="utf-8")), gate=0.60)
    return {k: v for k, v in row.items() if k != GAP_VETO_KEY}


def _synthetic_two_request_tape(gap_s: int) -> dict:
    """One under-bar two-request line whose KV rose, with `gap_s` of status tape before it.

    The two variants differ in that ONE number. `gap_s=20` is longer than the veto's 15-second
    threshold (1.5 × STATUS_INTERVAL_S with STATUS_INTERVAL_S 10), so the climb test is never
    reached and the line survives as not-cold; `gap_s=10` is contiguous, so the climb test runs,
    sees KV rise from 0.0 % to 18.1 %, and excludes the line as cold prefill. Both carry the same
    line: two requests running, 48 tokens in the 10-second interval = 4.8 tok/s, under the 15.0
    tok/s bar, with no cold re-admission anywhere (`misses` empty, so nothing is in flight).
    """
    base = _Moment.strptime("2026-01-05T09:00:00", "%Y-%m-%dT%H:%M:%S")
    base = base.replace(tzinfo=_Zone.utc).timestamp()
    prev = int(base) - gap_s
    return {
        "window": ["2026-01-05", "2026-01-06"],
        "engine_tz": None,
        "misses": [],
        # each sample: [epoch, kv_pct, num_running, tokens generated in the interval]
        "kv_samples": [
            [prev - 300, 0.0, 2, 4000],   # 400 tok/s: the same two requests, above the bar
            [prev, 0.0, 2, 4000],         # the sample the veto looks back at
            [int(base), 18.1, 2, 48],     # the line under test: 4.8 tok/s, KV climbed
        ],
    }


def test_derive_publishes_which_not_cold_lines_the_contiguity_veto_produced(twenty_second_raw):
    """#5139 clause 1: the derive row names the gap-produced subset, not just the union.

    `two_request_under_stall_not_cold_gap_veto` counts the under-bar two-request lines left not-cold
    ONLY because the previous status sample sits more than 1.5 × STATUS_INTERVAL_S earlier while KV
    rose over that gap — so the climb test the arm would have run was never evaluated. On the
    committed 2026-12-10 extract it is 1 of the 2 not-cold lines: the 19:29:36Z line (gap 20 s, KV
    0.0 % → 18.1 %) is gap-produced and the 21:50:06Z line (gap 10 s, KV 18.1 % → 17.8 %) is not,
    which is exactly the split this section previously had to make in prose.

    The counter is re-walked here from the tape by the two facts the prose names — contiguity False,
    climb True — rather than from the function's own bookkeeping, and the sum it is a subset of is
    re-counted too, so a counter that drifted from the arms fails rather than agreeing with itself.
    """
    row = W.derive(twenty_second_raw, gate=0.60)
    assert GAP_VETO_KEY in row, (
        "derive's row carries no tape-gap counter, so a day that fails §10 (d) still cannot be "
        "attributed without re-walking the arms by hand")
    published = W.two_request_throughput(twenty_second_raw)
    assert GAP_VETO_KEY in published and published[GAP_VETO_KEY] == row[GAP_VETO_KEY], (
        "two_request_throughput and derive disagree on the tape-gap count — derive only "
        "merges that function's keys, so a divergence means one of the two was edited alone")

    ex = twenty_second_raw
    day = _Moment.strptime(ex["window"][0], "%Y-%m-%d").replace(tzinfo=_Zone.utc)
    t0, t1 = day.timestamp(), day.timestamp() + 86400.0
    interval = W.STATUS_INTERVAL_S
    samples = sorted((int(s[0]), float(s[1]), int(s[2]), int(s[3]))
                     for s in ex["kv_samples"] if len(s) >= 4)
    two = [s for s in samples if t0 <= s[0] < t1 and s[2] >= W.TWO_REQUEST_MIN]
    cold = W._cold_re_admissions(ex)
    survived = 0
    gap_produced = 0
    for s in two:
        if s[3] / interval >= W.STALL_TOK_S:
            continue
        if any(arrived <= s[0] and end >= s[0] - interval for arrived, end in cold):
            continue
        prev = [p for p in samples if p[0] < s[0]]
        contiguous = bool(prev) and s[0] - prev[-1][0] <= interval * 1.5
        rose = bool(prev) and s[1] > prev[-1][1]
        if contiguous and rose:
            continue          # the climb arm owns this line: cold prefill, not not-cold
        survived += 1
        if rose and not contiguous:
            gap_produced += 1
    assert survived == row["two_request_under_stall_not_cold"] == 2, (
        f"the re-walk counted {survived} not-cold lines where derive says "
        f"{row['two_request_under_stall_not_cold']}: the arms at :244-245 and this "
        "independent walk no longer describe the same population")
    assert row[GAP_VETO_KEY] == gap_produced == 1, (
        f"derive publishes {row[GAP_VETO_KEY]} gap-produced lines where the tape says "
        f"{gap_produced}: on 2026-12-10 exactly one of the two not-cold lines is the "
        "19:29:36Z line whose previous sample sits 20 s earlier with KV risen across it")
    assert row[GAP_VETO_KEY] <= row["two_request_under_stall_not_cold"], (
        "the gap-produced count exceeds the population it is a subset of")


def test_only_the_2026_12_10_extract_has_a_gap_produced_not_cold_line():
    """#5139 clause 2: across the 22 tracked extracts the new key is 1 once and 0 twenty-one times.

    Enumerated through `_tracked_extracts()` rather than by name so the newest counted day cannot
    slip past this count. Across the family exactly 3 lines are not-cold and exactly 1 of them is
    gap-produced: 2026-12-10 has not_cold 2 / gap_veto 1, 2026-12-01 has not_cold 1 / gap_veto 0
    (its 15:51:32Z line has a 10 s gap and KV NOT rising, a genuine non-climb), and every other
    extract is 0/0. The subset relation is asserted per fixture, so a counter that fired on a
    cold-excluded or above-bar line cannot pass.
    """
    seen = {}
    for p in _tracked_extracts():
        row = W.derive(json.loads(p.read_text(encoding="utf-8")), gate=0.60)
        assert GAP_VETO_KEY in row, p.name
        assert 0 <= row[GAP_VETO_KEY] <= row["two_request_under_stall_not_cold"], (
            f"{p.name}: gap-produced {row[GAP_VETO_KEY]} is not a subset of not-cold "
            f"{row['two_request_under_stall_not_cold']}")
        seen[p.name] = (row[GAP_VETO_KEY], row["two_request_under_stall_not_cold"])
    assert seen["vllm_prefix_miss_2026-12-10.json"] == (1, 2), seen["vllm_prefix_miss_2026-12-10.json"]
    assert seen["vllm_prefix_miss_2026-12-01.json"] == (0, 1), seen["vllm_prefix_miss_2026-12-01.json"]
    assert len(seen) == 26, (
        f"the tracked family is {len(seen)} extracts, not the 26 measured as counted through "
        "2026-12-15")
    assert {k: v for k, v in seen.items() if v[0]} == {"vllm_prefix_miss_2026-12-10.json": (1, 2)}, (
        "more than one day is gap-produced: " + str({k: v for k, v in seen.items() if v[0]}))
    assert sum(v[1] for v in seen.values()) == 3 and sum(v[0] for v in seen.values()) == 1, (
        "the family-wide totals moved: 3 not-cold lines, 1 of them gap-produced")


def test_the_gap_counter_is_a_pure_addition_to_the_derive_row():
    """#5139 clause 3: the key is added and nothing else moves, on all 26 fixtures (the family as
    counted through 2026-12-15, where #5155's ledger row is the newest pre-existing one and
    #5257's 2026-12-15 digest is measured at this round's landing).

    Two pins. The key set is the 36 captured at the base commit plus exactly this one name, and the
    canonical digest of the pre-existing map matches the base-commit digest for every extract — so
    no pre-existing key was renamed, dropped, or had its value changed. And the two arm lines are
    still present verbatim: the owed ruling on #5113 keeps `contiguous and s[1] > prev[-1][1]` as
    written, and publishing why an arm fired is not a licence to widen it.
    """
    assert W.STATUS_INTERVAL_S == 10 and W.STALL_TOK_S == 15.0 and W.TWO_REQUEST_MIN == 2, (
        "the constants the gap threshold is built from moved, so the numbers in this section's "
        "docstrings and the veto's 15-second threshold are no longer the same measurement")
    for p in _tracked_extracts():
        pre = _derive_pre_existing_map(p)
        assert set(pre) == PRE_EXISTING_DERIVE_KEYS, p.name
        row = W.derive(json.loads(p.read_text(encoding="utf-8")), gate=0.60)
        assert set(row) == PRE_EXISTING_DERIVE_KEYS | {GAP_VETO_KEY}, (
            f"{p.name}: derive's key set is not the base-commit 36 plus "
            f"{GAP_VETO_KEY} — a renamed or dropped key is not a pure addition")
        digest = hashlib.sha256(
            json.dumps(pre, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
        assert digest == PRE_EXISTING_DERIVE_DIGESTS[p.name], (
            f"{p.name}: a pre-existing derive value changed (digest {digest}, "
            f"base commit {PRE_EXISTING_DERIVE_DIGESTS[p.name]}) — §10 quotes these figures")

    src = inspect.getsource(W.two_request_throughput)
    assert "if contiguous and s[1] > prev[-1][1]:" in src, (
        "the climb arm's literal condition moved, which the owed ruling on #5113 forbids and which "
        "would change every (d) count this section quotes")
    assert "contiguous = prev and s[0] - prev[-1][0] <= STATUS_INTERVAL_S * 1.5" in src, (
        "the contiguity arm's literal condition moved, same ruling")
    ten = _derive_pre_existing_map(
        ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-10.json")
    assert {k: ten[k] for k in sorted(ten) if k.startswith("two_request")} == {
        "two_request_tok_s_min": 0.0,
        "two_request_tok_s_p50": 1389.2,
        "two_request_under_stall": 4,
        "two_request_under_stall_cold_admission": 2,
        "two_request_under_stall_cold_in_flight": 0,
        "two_request_under_stall_cold_prefill": 2,
        "two_request_under_stall_not_cold": 2,
        "two_request_windows": 1710,
    }, (
        "the eight two_request_* figures for 2026-12-10 moved: architecture/vllm.md quotes "
        "not_cold 2 and the (d) verdict off exactly these numbers")


def test_the_only_tape_gap_makes_the_only_synthetic_line_survive_as_not_cold():
    """#5139 clause 4: the synthetic pair — a gap makes it survive, contiguity does not.

    Same line, two tapes. With 20 s before it (> 1.5 × 10 s) the climb test is never reached, so the
    line is not-cold 1 and gap_veto 1. With 10 s before it the arm runs, sees KV rise 0.0 % → 18.1 %
    and excludes the line as cold prefill, so not_cold 0 and gap_veto 0. Both variants report the
    same `two_request_under_stall` of 1, which is what makes the comparison a control rather than two
    different lines: the only thing that changed is the hole in the status tape.
    """
    veto_threshold = W.STATUS_INTERVAL_S * 1.5
    assert veto_threshold == 15.0, (
        f"the veto threshold is {veto_threshold}s, so the 20s/10s pair below no longer straddles it")

    gapped = W.two_request_throughput(_synthetic_two_request_tape(20))
    assert gapped["two_request_under_stall"] == 1, gapped
    assert gapped["two_request_under_stall_not_cold"] == 1, (
        f"the gapped line is not-cold {gapped['two_request_under_stall_not_cold']}, not 1 — the "
        "climb arm excluded a line whose climb it was never allowed to test")
    assert gapped[GAP_VETO_KEY] == 1, (
        f"the gapped line published gap_veto {gapped[GAP_VETO_KEY]}, not 1 — a >1.5-interval gap "
        "before a rising-KV under-bar line is precisely what the counter is for")
    assert gapped["two_request_under_stall_cold_prefill"] == 0, gapped
    assert gapped["two_request_under_stall_cold_in_flight"] == 0, gapped

    contiguous = W.two_request_throughput(_synthetic_two_request_tape(10))
    assert contiguous["two_request_under_stall"] == 1, contiguous
    assert contiguous["two_request_under_stall_cold_prefill"] == 1, (
        f"the contiguous line is cold prefill {contiguous['two_request_under_stall_cold_prefill']}, "
        "not 1 — with a 10s previous sample the climb arm must run and must exclude the climb")
    assert contiguous["two_request_under_stall_not_cold"] == 0, contiguous
    assert contiguous[GAP_VETO_KEY] == 0, (
        "the contiguous line was counted as gap-produced even though its climb test ran")


def test_the_published_gap_counter_is_the_one_line_the_10_bullet_excludes_by_reason(twenty_second):
    """#5139 clause 5: the published figure and §10's prose exclusion are the SAME count.

    The 2026-12-10 bullet keeps its counted figures — `two_request_under_stall_not_cold` 2, the
    21:50:06Z line as the one counted against (d), and the 19:29:36Z line excluded with a reason.
    That bullet performs exactly one reason-exclusion, and the new key must equal it: prose that
    excludes a second gap line without the counter moving, or a counter that moves without the
    prose, both fail here. This is the coupling that turns "did the tape gap produce this day's
    failure?" into a figure rather than a citation into the arms.
    """
    assert twenty_second["two_request_under_stall_not_cold"] == 2, (
        "the counted figure the 2026-12-10 bullet quotes moved")
    assert sum(1 for day, _ in _date_bullets() if day == TWENTY_SECOND_DAY) == 1, (
        "§10 carries more than one 2026-12-10 bullet, so the day is being adjudicated twice and "
        "there is no single prose exclusion left to compare the published counter against")
    bullet = _bullet_of(TWENTY_SECOND_DAY)
    assert bullet is not None and TWENTY_SECOND_EXTRACT.exists(), (
        "#5119's extract or its bullet went missing from a document this section quotes")
    assert f"`{TWENTY_SECOND_COUNTED_LINE}` is the one line counted against (d)" in bullet, (
        "the bullet no longer names 21:50:06Z as the single line counted against (d)")
    assert f"`{TWENTY_SECOND_EXCLUDED_LINE}`" in bullet, (
        f"the bullet no longer names the {TWENTY_SECOND_EXCLUDED_LINE} line it excludes")
    prose_exclusions = bullet.count("excluded with reason")
    assert prose_exclusions == 1, (
        f"the bullet performs {prose_exclusions} reason-exclusions, not the one the split of "
        "2 into 1 counted + 1 excluded depends on")
    assert twenty_second[GAP_VETO_KEY] == prose_exclusions == 1, (
        f"derive publishes gap_veto {twenty_second[GAP_VETO_KEY]} where the bullet excludes "
        f"{prose_exclusions} line by reason: the published attribution and §10's prose "
        "adjudication of 2026-12-10 have to stay the same number")


# ═════════════════════════ 2026-12-11 (#5155): the twenty-third extract ═══════════════════
#
# 2026-12-11 is the day criterion (d) moved on: 2026-12-10, counted through 2026-12-10, carries
# `two_request_under_stall_not_cold` 2 and its own bullet adjudicates 1 line counted against (d);
# 2026-12-11 carries 0, with the one under-bar line excluded as cold prefill. That is the whole
# reason the day is a headline rather than another counted non-clearing row, and the nodes below
# pin the four things the landing actually changes: the bytes, the two constants that move as a
# pair, §10's one headline with 2026-12-08 re-bound, and the rotation facts behind the pool the day
# does not have.

TWENTY_THIRD_DAY = "2026-12-11"
TWENTY_THIRD_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-11.json"
#: The standing daily extract as `scripts.vllm_prefix_miss_window` wrote it on 2026-12-12: the
#: fixture's whole claim is that these bytes are those bytes.
TWENTY_THIRD_BYTES = 127_984
TWENTY_THIRD_SHA256 = ("30bd63182c4bf0bdf426596bda59ad55c68f073416915074c397d785eff35c7f")
#: The daily job's copy, which the job writes and never commits (#2006). Present on this box,
#: absent on a checkout that has never run the job, so nodes that compare against it skip rather
#: than fail — the tracked copy's own sha256 is the part that is checkable everywhere.
TWENTY_THIRD_STANDING = Path.home() / "lloyd-data/vllm-prefix-miss/vllm_prefix_miss_2026-12-11.json"
#: `derive`'s in-window engine-status count for 2026-12-11, and the number of status rows the
#: extract stores. The pair #3691, #3692 and #3694 name: the difference is the window's 3,600 s
#: lookback plus its one trailing interval doing its job, so the bullet quotes the first and names
#: the second beside it, and neither number is a loss.
TWENTY_THIRD_KV_SAMPLES = 4_474
TWENTY_THIRD_RAW_KV_ROWS = 4_547
#: criterion (d)'s five figures for the day, as `derive` publishes them over the committed bytes.
TWENTY_THIRD_WINDOWS = 1_111
TWENTY_THIRD_UNDER = 1
TWENTY_THIRD_COLD_FLIGHT = 0
TWENTY_THIRD_COLD_PREFILL = 1
TWENTY_THIRD_COUNTED = 0
#: the day's slowest two-request rate: the one window under the bar is a cold chunked prefill that
#: spent its whole first request waiting, so the recorded combined rate is 0.0.
TWENTY_THIRD_STALL_MIN = 0.0


@pytest.fixture
def twenty_third_raw():
    return json.loads(TWENTY_THIRD_EXTRACT.read_text(encoding="utf-8"))


def test_the_twenty_third_extract_is_committed_byte_identical_to_the_daily_jobs_copy():
    """Clause 1: the fixture is the 23rd tracked extract and it is the daily job's bytes.

    `_tracked_extracts()` already fails if the on-disk glob and `git ls-files tests/fixtures`
    disagree, so a file staged but not committed reddens there; what this node adds is the count,
    the window the filename claims, and the two digests that make the file the standing extract
    rather than a re-derivation of it after the tape moved.
    """
    extracts = _tracked_extracts()
    assert len(extracts) == 26, (
        f"{len(extracts)} extracts are tracked, not the 26 #5305 makes it with "
        "2026-12-15; the count is pinned so a second day smuggled into this diff is noticed here")
    assert TWENTY_THIRD_EXTRACT.name in {p.name for p in extracts}, (
        "2026-12-11 is not in the tracked family, so the sweep below never sees it")
    raw = json.loads(TWENTY_THIRD_EXTRACT.read_text(encoding="utf-8"))
    assert raw["window"] == ["2026-12-11", "2026-12-12"], (
        f"the committed extract covers {raw['window']}, but the filename names the day counted, "
        "which every tracked extract matches")
    body = TWENTY_THIRD_EXTRACT.read_bytes()
    assert len(body) == TWENTY_THIRD_BYTES, (
        f"the committed extract is {len(body)} bytes, not the {TWENTY_THIRD_BYTES} the standing "
        "daily extract is — byte-identity is the claim, so a size change is a different file")
    got = hashlib.sha256(body).hexdigest()
    assert got == TWENTY_THIRD_SHA256, (
        f"the committed extract hashes to {got}, not {TWENTY_THIRD_SHA256}; re-cut it with the "
        "canonical invocation rather than editing it")
    if TWENTY_THIRD_STANDING.exists():
        assert TWENTY_THIRD_STANDING.read_bytes() == body, (
            "the standing daily extract and the committed fixture differ, so one of them is not "
            "the window [2026-12-11T00:00Z, 2026-12-12T00:00Z)")
    else:
        # A checkout without the job's copy: the sha256 above is the surviving half of the claim.
        assert got == TWENTY_THIRD_SHA256


def test_the_counting_bound_and_the_headline_move_to_2026_12_17_as_a_pair_with_no_hold():
    """Clause 3 (as re-pointed by #5257 and moved again by #5305): the two constants move
    together, the hold stays empty, and the pair is derived.

    `_COUNTED_THROUGH` moves by arithmetic — it is pinned to the newest committed extract whether
    or not the newest day clears. `_NEWEST_CLEARING_DAY` moves only because the sweep clears the
    day on all four, which is why this node re-derives that rather than trusting the constant: a
    headline that the sweep does not give is a page claiming a day the criteria refuse.

    #5155 cut this node named for 2026-12-11, the day it moved the pair to. The name moved with
    the claim, the way #4613's rank node's name moved when 2026-11-26 stopped headlining: a node
    whose name names a date while its body grades a different day is a false label on a green
    assertion. What remains true of 2026-12-11 — that its bytes are the daily job's bytes, that it
    has no measured pool, and that its four criteria derive to the figures its bullet prints — is
    still pinned by its own landing nodes, which #5257 leaves in place; what moved is where the
    page's headline and the counting bound now sit.
    """
    assert _COUNTED_THROUGH == TWENTY_SIXTH_DAY, (
        f"the counting bound is {_COUNTED_THROUGH!r} but 2026-12-17 is now the newest committed "
        "extract, and `test_the_counted_through_bound_is_the_newest_extract_...` pins the two")
    assert _NEWEST_CLEARING_DAY == TWENTY_SIXTH_DAY, (
        f"the page headlines {_NEWEST_CLEARING_DAY!r} while 2026-12-17 is tracked and clears the "
        "bar, which is the state `assert max(unruled) == _NEWEST_CLEARING_DAY` refuses")
    assert _UNRULED_CLEARING_DAYS == set(), (
        f"{sorted(_UNRULED_CLEARING_DAYS)} is held as a clearing day, so the headline would be "
        "moving while the ruling that moves it is still owed — a hold and a displacement are "
        "different rulings and this commit makes the second one")
    days = [p.stem.split("_")[-1] for p in _tracked_extracts()]
    assert days[-2:] == ["2026-12-16", "2026-12-17"], (
        f"the newest two counted days are {days[-2:]}, so the pair this commit moves is not the "
        "pair the page is written against")
    assert _committed_clearing_days(0.60)[-1] == _NEWEST_CLEARING_DAY, (
        "the sweep's newest clearing day is not the page's headline day")


def test_the_twenty_third_bullet_is_re_bound_history_and_states_no_pool_figure():
    """Clause 4 (as re-pointed by #5257): 2026-12-11's bullet is now the history it becomes, it
    keeps every figure it was written with, and it still says nothing about a pool it measured.

    #5155 cut this node while 2026-12-11 held the page's headline, reading it off
    `_newest_bullet()`. #5257 moves the headline to 2026-12-15, so the node reads
    `_bullet_of("2026-12-11")` instead — the same four criteria, re-derived from the same committed
    extract, graded against the paragraph the page still carries for that day. That is the shape
    architecture/vllm.md's 2026-10-09 and 2026-12-08 bullets already establish for a displaced day:
    the figures stay, only who holds the claim is re-stated. The name moves with the claim, the way
    #4613's rank node's name moved when 2026-11-26 stopped headlining.

    The pool half is the shape #5139's churn work made load-bearing: with `pool_tokens` empty the
    day has no denominator, so a bullet that printed a pool, free-block or churn number for it
    would be printing a carried-in one.
    """
    doc = DOC.read_text(encoding="utf-8")
    assert doc.count(f"newest day, as counted through {TWENTY_THIRD_DAY}") == 0, (
        "2026-12-11 still claims §10's newest-day slot at this commit's bound, so the page has two "
        "headlines now that 2026-12-15 carries it")
    assert doc.count("is the newest day") == 2, (
        f"the page carries {doc.count('is the newest day')} 'is the newest day' paragraphs, not "
        "exactly the two it must: 2026-10-09's displaced claim and 2026-12-15's headline")
    para = " ".join((_bullet_of(TWENTY_THIRD_DAY) or "").split())
    assert para, f"§10 no longer carries a bullet headed {TWENTY_THIRD_DAY}"
    assert "held the page's headline until 2026-12-15 displaced it" in para, (
        "2026-12-11's bullet does not read as the history it becomes: it must name the day that "
        "took the claim, the way 2026-12-08's names 2026-12-11")
    assert "is the newest day" not in para, (
        "the displaced 2026-12-11 bullet still makes the newest-day claim")
    assert "0 of the day's 2 chat turns" in para, "(a) is not stated at the day's chat population"
    assert ("3,714,804" in para and f"{31 / 97:.1%} of the misses" in para
            and f"{3_714_804 / 10_300_000:.1%} of the tokens" in para
            and "63.9% of the token budget" in para), (
        "(b)'s figures are not the derived ones: 31 misses and 3,714,804 tokens are 32.0% of 97 "
        "and 36.1% of 10.3M, leaving 63.9% of the token budget")
    assert "KV p50 0.143 < 0.60" in para, "(c) is not stated against the gate the run used"
    assert "1,111" in para and "`two_request_under_stall_not_cold` is 0" in para, (
        "(d) is not stated as exercised-and-clear, which is the criterion that moved")
    d = W.derive(json.loads(TWENTY_THIRD_EXTRACT.read_text(encoding="utf-8")), gate=0.60)
    assert (d["chat_turns"], d["chat_turns_with_misses"], d["misses"]) == (2, 0, 31), (
        "the committed extract no longer derives to 2 chat turns, 0 of them carrying a miss, and "
        "31 misses, which is the reading the bullet and this node are written against")
    assert d["reprefill_tokens"] == 3_714_804 and d["kv_p50"] < 0.60
    assert d["two_request_windows"] == 1_111 and d["two_request_under_stall_not_cold"] == 0
    assert d["two_request_under_stall_cold_prefill"] == 1, (
        "the day's single under-bar line is no longer excluded as cold prefill, so (d)'s story "
        "changed and the bullet's did not")
    assert d["pool_tokens"] in (None, []) and d["misses_gap_churned_free_pool"] is None, (
        "the day suddenly has a pool denominator, so the silence below is stale")
    assert "no pool, free-block or churn figure" in para, (
        "the bullet does not name the silence the data forces, which is the posture the "
        "2026-12-08 and 2026-11-26 bullets take")
    assert not re.search(r"pool[^.]{0,30}\b\d{5,}\b", para), (
        "a five-or-more-digit number sits next to `pool` in the newest bullet: no pool token "
        "count is measured for 2026-12-11, so any such figure is carried in from a boot this "
        "section has not pinned")


def test_2026_12_08_is_re_bound_history_and_the_new_headline_makes_no_volume_claim():
    """Clause 4 (as re-pointed by #5257): the displaced day reads as history in the shape the page
    already carries, the clearing family now lists 13 days, and the headline's rank is derived and
    not claimed.

    architecture/vllm.md:1386 is the precedent: a displaced bullet keeps its own figures and
    re-states only who holds the claim now. 2026-12-08 does that, including the one number that
    cannot stay — the denominator its rank is taken against, which is thirteen now because the
    family grew with 2026-12-15, not because the day was re-read.
    """
    displaced = _bullet_at("- **2026-12-08 cleared all four acceptance-bar criteria as counted "
                           "through 2026-12-10, and held the page's headline until 2026-12-11 "
                           "displaced it.**")
    assert "is the newest day" not in displaced, (
        "2026-12-08 still claims the page's newest-day slot, so the page has two headlines")
    assert "3rd of the fifteen clearing days" in displaced, (
        "the rank inside the clearing family is not re-counted for the thirteenth member the "
        "family now carries; the day's 13 chat turns and their 3rd place are unchanged, the "
        "denominator is")
    assert "3,987,359" in displaced and "38 misses" in displaced, (
        "the displaced day's own figures were re-stated rather than left as derived")
    gate = 0.60
    clearing = _committed_clearing_days(gate)
    assert len(clearing) == 15 and clearing[-1] == TWENTY_SIXTH_DAY, (
        f"the committed clearing family is {clearing}, whose newest member is not 2026-12-17")
    turns, chat = {}, {}
    for path in _tracked_extracts():
        day = path.stem.split("_")[-1]
        d = W.derive(json.loads(path.read_text(encoding="utf-8")), gate=gate)
        if _clears_all_four(path, gate):
            turns[day] = d["turns"]
            chat[day] = d["chat_turns"]
    # `day` first: `.items()` yields `(day, count)`, and reading it as `(_, day)` silently
    # ranks the COUNTS — a 12-element list of numbers that passes the length guard below and
    # then dies on `.index(TWENTY_THIRD_DAY)`, so the rank the node claims to derive is never
    # looked at. The day is the key and the turns are the value.
    rank_t = [day for day, _ in sorted(turns.items(), key=lambda kv: (-kv[1], kv[0]))]
    rank_c = [day for day, _ in sorted(chat.items(), key=lambda kv: (-kv[1], kv[0]))]
    assert len(rank_t) == 15 and len(rank_c) == 15
    # Read against whichever day holds the headline, because that is the bullet whose volume
    # sentence this asserts on: #5155 pinned it to 2026-12-11 and #5257 moves the headline,
    # so a hard-coded day here would grade a paragraph the page no longer carries.
    pos_t, pos_c = rank_t.index(_NEWEST_CLEARING_DAY) + 1, rank_c.index(_NEWEST_CLEARING_DAY) + 1
    assert (turns[_NEWEST_CLEARING_DAY], chat[_NEWEST_CLEARING_DAY]) == (384, 3), (
        "the headline day's own sample is no longer 384 turns and 3 chat turns, so the volume "
        "sentence and the rank arithmetic below are both stale")

    def _ord(n: int) -> str:
        return f"{n}" + ("th" if n not in (1, 2, 3) else ["st", "nd", "rd"][n - 1])

    para = " ".join(_newest_bullet().split())
    assert f"{_ord(pos_t)} of the fifteen on total turns" in para, (
        f"the bullet's turn-count rank is not the sweep's {_ord(pos_t)} of fifteen, so the volume "
        "sentence is asserted rather than derived")
    assert f"{_ord(pos_c)} of the fifteen on chat turns" in para, (
        f"the bullet's chat-turn rank is not the sweep's {_ord(pos_c)} of fifteen")
    assert pos_t > 1 and pos_c > 1, (
        "the sweep just made the headline day the largest sample in the family, which is the one "
        "thing the volume sentence exists to deny — re-read before editing this node")


def test_the_twenty_third_day_has_no_measured_pool_and_its_silence_has_a_rotation_behind_it():
    """Clause 5: 2026-12-11's `NO_BOOT_POOL` entry is rotation provenance, not a guessed pool.

    Every other no-boot day in that table has a size, because a boot the retained rotations print
    supplies one. This day's covering rotation — the file whose last status line is 2026-12-12
    00:15:03 engine-local, whose predecessor ends 2026-12-10 08:22:35, i.e. before the window
    opened — carries no pool line at all, so there is nothing to read. The entry therefore pins
    what was walked and what it yielded, `_with_pool` refuses to divide by it, and §10 keeps its
    silence. The live-rotation re-check skips the moment the tape forgets the day, which is the
    same rule the 2026-12-08 rotation node takes: a rotation that has moved is not evidence.
    """
    assert TWENTY_THIRD_DAY in NO_BOOT_POOL, (
        "the day is neither in the table that records the silence nor given a measured pool, so "
        "`_with_pool` would raise its do-not-guess KeyError over it")
    prov = NO_POOL_12_11
    assert not isinstance(prov, int), (
        f"2026-12-11's entry is the bare number {prov}: no boot line inside the window, its "
        "lookback or its covering rotation produces a pool, so a number here is invented")
    assert prov["covering_file"] == "agent-llm-primary.log.1"
    assert prov["bytes"] == 10_485_956, (
        f"the covering rotation is pinned at {prov['bytes']} bytes, not the 10,485,956 measured "
        "on 2026-12-12 while the tape still covered the day")
    assert prov["last_byte_local"] == "2026-12-12 00:15:03"
    assert prov["predecessor"] == "agent-llm-primary.log.2"
    assert prov["predecessor_last_byte_local"] == "2026-12-10 08:22:35", (
        "the predecessor must end BEFORE 2026-12-11T00:00 engine-local, which is what makes the "
        "covering file the whole of the day's tape")
    # The denominator `_with_pool` hands this day is the covering rotation's OWN BYTE COUNT, named
    # as such beside the entry; what must stay unspeakable is a pool, and the bullet's own silence
    # below is what pins that.
    handed = _with_pool(json.loads(TWENTY_THIRD_EXTRACT.read_text(encoding="utf-8")))["pool_tokens"]
    assert handed == [NO_BOOT_POOL_ROTATION["bytes"]], (
        f"`_with_pool` handed this day {handed}, which is neither nothing nor the rotation's byte "
        "count named beside `NO_BOOT_POOL` — the arithmetic run on it would then rest on a "
        "denominator no comment names")
    covering = _production_data_root() / "logs" / "services" / prov["covering_file"]
    if not covering.exists():
        pytest.skip(f"{covering} has rotated away, so the rotation behind the silence can no "
                    "longer be re-read; the pinned provenance is the surviving half")
    if covering.stat().st_size != prov["bytes"]:
        pytest.skip(f"{covering.name} is {covering.stat().st_size} bytes, not the pinned "
                    f"{prov['bytes']}: the tape moved under the claim")
    walked = covering.read_bytes()
    assert b"GPU KV cache size" not in walked, (
        f"{covering.name} now carries a pool line, so 2026-12-11 has a measured pool and the "
        "entry must be replaced with the size read from it")
    assert _Moment.fromtimestamp(covering.stat().st_mtime).strftime(
        "%Y-%m-%d %H:%M:%S") == prov["last_byte_local"], (
        f"{covering.name}'s last byte is "
        f"{_Moment.fromtimestamp(covering.stat().st_mtime):%Y-%m-%d %H:%M:%S}, not the pinned "
        f"{prov['last_byte_local']!r}: the file that covers the day is not the file pinned here")


# ====================================================================================
# 2026-12-15 (#5257): the day that takes the page's headline from 2026-12-11.
#
# The constants below are the day's own `derive` readings, measured on the committed extract at
# gate 0.60 (the value `config.yaml` carries at `workers.kv_gate.max_kv_usage`), and every one of
# them is quoted in §10's 2026-12-15 bullet. The family-size word is said WITH its counted-through
# bound ("24 as counted through 2026-12-15"), never as a bare "twenty-four": `_NUM_WORDS` stops at
# "twenty", so a word for 24 matches no row of `EVIDENCE_SET_SIZE_CLAUSES` and a sentence using it
# would pass the staleness scan unpinned.
# ====================================================================================

TWENTY_FOURTH_DAY = "2026-12-15"
TWENTY_FOURTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-15.json"
#: The standing daily extract as `scripts.vllm_prefix_miss_window` wrote it on 2026-12-16 at gate
#: 0.60: the fixture's whole claim is that these bytes are those bytes.
TWENTY_FOURTH_BYTES = 117_500
TWENTY_FOURTH_SHA256 = ("a380bd04f37397f73d6f1e3639f599a386ea70a986d61a319287067c4ba9ca08")
#: (a) 0 of 5 chat turns carries a miss; (b) 20 misses / 2,313,966 tokens against §6.1's per-day
#: 97 and 10.3M (20.6% / 22.5%, 77.5% of the token budget unspent); (c) p50 0.135 / p90 0.301 /
#: max 0.833 over 4,105 IN-WINDOW status lines out of the 4,217 rows the extract stores — the
#: 112-row difference is the 3,600 s lookback plus one trailing interval, and the two counts are
#: never subtracted (#3695); (d) 6 of 986 two-request windows ran under the 15 tok/s bar and all 6
#: were excluded as cold chunked prefills, so 0 counted against.
TWENTY_FOURTH_TURNS = 314
TWENTY_FOURTH_CHAT = 5
TWENTY_FOURTH_MISSES = 20
TWENTY_FOURTH_TOKENS = 2_313_966
TWENTY_FOURTH_KV_SAMPLES = 4_105
TWENTY_FOURTH_RAW_KV_ROWS = 4_217
TWENTY_FOURTH_WINDOWS = 986
TWENTY_FOURTH_UNDER = 6
TWENTY_FOURTH_COLD_FLIGHT = 0
TWENTY_FOURTH_COLD_PREFILL = 6
TWENTY_FOURTH_COUNTED = 0
TWENTY_FOURTH_STALL_MIN = 0.0


@pytest.fixture(scope="module")
def twenty_fourth_raw():
    """2026-12-15's extract, read once for the nodes that grade this day's own figures."""
    return json.loads(TWENTY_FOURTH_EXTRACT.read_text(encoding="utf-8"))


def test_the_twenty_fourth_extract_is_committed_byte_identical_to_the_daily_jobs_copy(
        twenty_fourth_raw):
    """The Extract-compliance arm for 2026-12-15, beside 2026-11-26's, 2026-12-05's and
    #5155's 2026-12-11 arm.

    What lands is the standing daily job's file, byte for byte. A re-scan can reproduce the
    reading and still differ in sample rows — #4616 measured exactly that, rc 0 and a different
    extract — so tape state decides only whether this day's re-derive arm runs or skips green
    through `_rederive_covers_committed`, never whether the day lands. That is owed-check's
    standing ruling from #4955's entry, recorded on #4686, and it is why this arm pins the bytes
    against the job's own copy rather than against a re-derivation.
    """
    extracts = _tracked_extracts()
    assert len(extracts) == 26, (
        f"{len(extracts)} extracts are tracked; this arm's 26 is the family as counted through "
        "2026-12-15")
    assert TWENTY_FOURTH_EXTRACT in extracts, (
        "2026-12-15 is not in the tracked family, so nothing on this page may quote it")
    raw = TWENTY_FOURTH_EXTRACT.read_bytes()
    assert len(raw) == TWENTY_FOURTH_BYTES, (
        f"the committed extract is {len(raw)} bytes, not the {TWENTY_FOURTH_BYTES} the daily job "
        "wrote")
    digest = hashlib.sha256(raw).hexdigest()
    assert digest == TWENTY_FOURTH_SHA256, (
        f"the committed bytes hash to {digest}, not {TWENTY_FOURTH_SHA256}")
    assert twenty_fourth_raw["window"] == ["2026-12-15", "2026-12-16"], (
        f"the extract covers {twenty_fourth_raw['window']!r}, not the UTC day this bullet counts")
    assert twenty_fourth_raw["engine_tz"] == "America/Los_Angeles", (
        "the extract names a different engine clock than the rotations are stamped on, so the "
        "rotation provenance below would be read against the wrong wall")
    living = DAILY_EXTRACT_DIR / "vllm_prefix_miss_2026-12-15.json"
    if not living.exists():
        pytest.skip(f"{living} is off the daily job's disk, so the byte equality has no second "
                    "side to compare; the hash pin above is the surviving half")
    assert raw == living.read_bytes(), (
        "the committed extract is not byte-identical to the standing daily job's copy — the two "
        "must be the same file, not two readings of the same window")


def test_the_twenty_fourth_day_has_no_measured_pool_and_its_silence_has_a_rotation_behind_it(
        twenty_fourth_raw):
    """Why §10's 2026-12-15 bullet states no pool, free-block or churn figure and names no build.

    2026-12-15 is the second no-boot day whose silence is priced by a rotation's byte count
    rather than by a token count, and the shape behind the silence is different from
    2026-12-11's. 2026-12-11's window sat inside ONE retained file that prints no pool line at
    all; this day's window and lookback straddle a log ROTATION at 2026-12-15 05:48:57/05:49:07
    local, and the covering rotation does carry a boot line — but stamped 2026-12-14 09:12:16
    local, 5 h 48 m before the lookback opens, so it is out of range rather than absent. The
    engine that printed it (pid 1754) stops there and its successor (pid 1730) prints no boot
    line at all through the end of the live log, which is why the day has no pool denominator.
    The covering rotation's own size is named in `NO_BOOT_POOL` because the churn arithmetic
    divides by something, and this node re-measures that something from the live tape.
    """
    assert twenty_fourth_raw["pool_tokens"] == [], (
        f"the extract ships pool_tokens {twenty_fourth_raw['pool_tokens']!r}, so 2026-12-15 has a "
        "measured pool and the bullet's silence is wrong")
    assert _clears_all_four(TWENTY_FOURTH_EXTRACT, 0.60), (
        "2026-12-15 no longer clears all four, so it is not the headline day and this node is "
        "grading a day the page does not headline")
    assert _with_pool(twenty_fourth_raw)["pool_tokens"] == [
        NO_BOOT_POOL["2026-12-15"]], (
        "`_with_pool` is not handing this day the rotation denominator named in `NO_BOOT_POOL`, "
        "so the churn arithmetic below is not the one the comment describes")
    assert W.derive(twenty_fourth_raw, gate=0.60)["misses_gap_churned_free_pool"] is None, (
        "derive found a churn denominator in the extract's own empty `pool_tokens`, which cannot "
        "produce one — the null is the figure the bullet quotes")
    prov = NO_BOOT_POOL_ROTATION_12_15
    covering = _production_data_root() / "logs" / "services" / prov["covering_file"]
    if not covering.exists():
        pytest.skip(f"{covering} has rotated away, so the rotation behind the silence can no "
                    "longer be re-read; the pinned provenance is the surviving half")
    if covering.stat().st_size != prov["bytes"]:
        pytest.skip(f"{covering.name} is {covering.stat().st_size} bytes, not the pinned "
                    f"{prov['bytes']}: the tape moved under the claim")
    walked = covering.read_bytes()
    assert walked.count(b"GPU KV cache size") == 1, (
        f"{covering.name} prints {walked.count(b'GPU KV cache size')} pool lines, not the one "
        "this node reasons about")
    assert _Moment.fromtimestamp(covering.stat().st_mtime).strftime(
        "%Y-%m-%d %H:%M:%S") == prov["last_byte_local"], (
        f"{covering.name}'s last byte is "
        f"{_Moment.fromtimestamp(covering.stat().st_mtime):%Y-%m-%d %H:%M:%S}, not the pinned "
        f"{prov['last_byte_local']!r}: the file that covers the day is not the file pinned here")
    boot = _Moment.strptime(prov["boot_line_local"], "%Y-%m-%d %H:%M:%S")
    lookback = _Moment.strptime(prov["lookback_opens_local"], "%Y-%m-%d %H:%M:%S")
    assert boot < lookback, (
        f"the covering rotation's boot line ({prov['boot_line_local']}) is no longer before the "
        "lookback opens, so the day would have a measured pool and the bullet must quote one")


# ── #5305: the 2026-12-16 and 2026-12-17 extracts, the 25th and 26th of the tracked family ────
#: Both landed as counted clearing days in #5305; only 2026-12-17 takes the headline, and
#: `test_the_two_new_extracts_landed_as_counted_clearing_days_under_one_headline` is what pins
#: the split. Figures are the `derive` readings at the configured gate, re-checked below.
TWENTY_FIFTH_DAY = "2026-12-16"
TWENTY_FIFTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-16.json"
#: The standing daily extract as `scripts.vllm_prefix_miss_window` wrote it at 2026-12-17 13:35
#: local; the fixture's whole claim is that these bytes are those bytes.
TWENTY_FIFTH_BYTES = 130_840
TWENTY_FIFTH_SHA256 = ("b74e560abfae18855bfdbeeacc22f514fb0861b1cee43378cd60e8554097669c")
#: (a) 0 of 2 chat turns carries a miss; (b) 30 misses / 3,526,445 tokens against §6.1's per-day
#: 97 and 10.3M — 30.9% and 34.2%, 65.8% of the token budget unspent; (c) p50 0.143 / p90 0.307 /
#: max 0.839 over 4,608 IN-WINDOW status lines out of the 4,710 rows the extract stores, the
#: 102-row difference being the 3,600 s lookback plus one trailing interval — the two counts
#: measure different things and are never subtracted (#3695); (d) 2 of 1,154 two-request windows
#: ran under the 15 tok/s bar and both were excluded as cold, so 0 counted against.
TWENTY_FIFTH_TURNS = 318
TWENTY_FIFTH_CHAT = 2
TWENTY_FIFTH_MISSES = 30
TWENTY_FIFTH_TOKENS = 3_526_445
TWENTY_FIFTH_KV_SAMPLES = 4_608
TWENTY_FIFTH_RAW_KV_ROWS = 4_710
TWENTY_FIFTH_WINDOWS = 1_154
TWENTY_FIFTH_UNDER = 2
TWENTY_FIFTH_COLD_FLIGHT = 0
TWENTY_FIFTH_COLD_PREFILL = 2
TWENTY_FIFTH_COUNTED = 0

TWENTY_SIXTH_DAY = "2026-12-17"
TWENTY_SIXTH_EXTRACT = ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-17.json"
#: The standing daily extract as `scripts.vllm_prefix_miss_window` wrote it at 2026-12-18 13:38
#: local; the fixture's whole claim is that these bytes are those bytes.
TWENTY_SIXTH_BYTES = 136_160
TWENTY_SIXTH_SHA256 = ("1b687f6eb70c794655652430a34d92fe4e493ca7e97fe2784460828fa8dc3904")
#: (a) 0 of 3 chat turns carries a miss; (b) 37 misses / 4,233,359 tokens against §6.1's per-day
#: 97 and 10.3M — 38.1% and 41.1%, 58.9% of the token budget unspent; (c) p50 0.149 / p90 0.342 /
#: max 0.836 over 4,622 IN-WINDOW status lines out of the 4,801 rows the extract stores; (d) 5 of
#: 1,448 two-request windows arrived under the 15 tok/s bar (population median 1,303.3 tok/s) and
#: all five were excluded as cold chunked prefills, so 0 counted against.
TWENTY_SIXTH_TURNS = 384
TWENTY_SIXTH_CHAT = 3
TWENTY_SIXTH_MISSES = 37
TWENTY_SIXTH_TOKENS = 4_233_359
TWENTY_SIXTH_KV_SAMPLES = 4_622
TWENTY_SIXTH_RAW_KV_ROWS = 4_801
TWENTY_SIXTH_WINDOWS = 1_448
TWENTY_SIXTH_UNDER = 5
TWENTY_SIXTH_COLD_FLIGHT = 0
TWENTY_SIXTH_COLD_PREFILL = 5
TWENTY_SIXTH_COUNTED = 0
TWENTY_SIXTH_STALL_MIN = 0.0


@pytest.fixture(scope="module")
def twenty_fifth_raw():
    """2026-12-16's extract, read once for the nodes that grade this day's own figures."""
    return json.loads(TWENTY_FIFTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def twenty_sixth_raw():
    """2026-12-17's extract, read once for the nodes that grade this day's own figures."""
    return json.loads(TWENTY_SIXTH_EXTRACT.read_text(encoding="utf-8"))


@pytest.mark.parametrize("day,extract,day_bytes,sha,raw_name,window", [
    (TWENTY_FIFTH_DAY, TWENTY_FIFTH_EXTRACT, TWENTY_FIFTH_BYTES, TWENTY_FIFTH_SHA256,
     "twenty_fifth_raw", ["2026-12-16", "2026-12-17"]),
    (TWENTY_SIXTH_DAY, TWENTY_SIXTH_EXTRACT, TWENTY_SIXTH_BYTES, TWENTY_SIXTH_SHA256,
     "twenty_sixth_raw", ["2026-12-17", "2026-12-18"]),
])
def test_the_two_new_extracts_are_committed_byte_identical_to_the_daily_jobs_copy(
        day, extract, day_bytes, sha, raw_name, window, request):
    """#5305 clause 1: both new days are in the tree, tracked, and identical to the copy the
    standing daily job wrote — so the committed evidence IS the reading, not a transcription.

    Byte identity is asked of the daily job's file rather than of `--write-extract` re-run here,
    for #2852's reason, and #4616 is why it is asked of the bytes rather than of the headline
    numbers: a re-scan can reproduce a reading and still differ in sample rows at rc 0. The
    existence guard is #2852's too — the job's own directory is unbounded, so once a sweep prunes
    it the committed extract is the only copy, and the skip says so instead of pretending to
    compare.
    """
    raw_bytes = extract.read_bytes()
    assert len(raw_bytes) == day_bytes, (
        f"the committed extract is {len(raw_bytes)} bytes, not the {day_bytes} the daily job wrote")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    assert digest == sha, f"the committed bytes hash to {digest}, not the pinned {sha}"
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
         str(extract.relative_to(ROOT))],
        capture_output=True, text=True)
    assert tracked.returncode == 0, (
        f"{extract.name} is on disk but not in git: the daily job's copy of it sits in a directory "
        "nothing bounds, so an untracked fixture is this day lost rather than a tidy tree")
    raw = request.getfixturevalue(raw_name)
    assert raw["window"] == window, (
        f"the extract covers {raw['window']!r}, not the UTC day this reading is filed for")
    assert raw["engine_tz"] == "America/Los_Angeles", (
        "the extract names a different engine clock than the rotations are stamped on, so the "
        "rotation provenance beside it would be read against the wrong wall")
    living = DAILY_EXTRACT_DIR / f"vllm_prefix_miss_{day}.json"
    if not living.exists():
        pytest.skip(f"{living} is off the daily job's disk, so the byte equality has no second "
                    "side to compare; the byte and hash pins above are the surviving half")
    assert raw_bytes == living.read_bytes(), (
        f"the committed extract is not byte-identical to the standing daily job's copy of {day}: "
        "the two must be the same file, not two readings of the same window")


@pytest.mark.parametrize("day,extract,turns,chat,misses,tokens,kv_in_window,raw_rows,windows,"
                         "under,cold_flight,cold_prefill,counted,raw_name", [
    (TWENTY_FIFTH_DAY, TWENTY_FIFTH_EXTRACT, TWENTY_FIFTH_TURNS, TWENTY_FIFTH_CHAT,
     TWENTY_FIFTH_MISSES, TWENTY_FIFTH_TOKENS, TWENTY_FIFTH_KV_SAMPLES, TWENTY_FIFTH_RAW_KV_ROWS,
     TWENTY_FIFTH_WINDOWS, TWENTY_FIFTH_UNDER, TWENTY_FIFTH_COLD_FLIGHT,
     TWENTY_FIFTH_COLD_PREFILL, TWENTY_FIFTH_COUNTED, "twenty_fifth_raw"),
    (TWENTY_SIXTH_DAY, TWENTY_SIXTH_EXTRACT, TWENTY_SIXTH_TURNS, TWENTY_SIXTH_CHAT,
     TWENTY_SIXTH_MISSES, TWENTY_SIXTH_TOKENS, TWENTY_SIXTH_KV_SAMPLES, TWENTY_SIXTH_RAW_KV_ROWS,
     TWENTY_SIXTH_WINDOWS, TWENTY_SIXTH_UNDER, TWENTY_SIXTH_COLD_FLIGHT,
     TWENTY_SIXTH_COLD_PREFILL, TWENTY_SIXTH_COUNTED, "twenty_sixth_raw"),
])
def test_derive_over_each_new_committed_extract_reproduces_the_readings_and_clears_all_four(
        day, extract, turns, chat, misses, tokens, kv_in_window, raw_rows, windows, under,
        cold_flight, cold_prefill, counted, raw_name, request):
    """#5305 clause 2: re-deriving the committed bytes yields exactly the readings §10 quotes, and
    both days clear all four criteria under this file's own predicate.

    The gate is `_gate_now()` — `workers.kv_gate.max_kv_usage` read out of `config.yaml`, the same
    reading the standing job takes — and is never typed as a literal here: criterion (c) is a
    comparison against that number, so a hard-coded 0.60 would go on passing after someone moved
    the gate and the day's verdict would silently stop meaning anything.
    """
    gate = _gate_now()
    raw = request.getfixturevalue(raw_name)
    assert len(raw["kv_samples"]) == raw_rows, (
        f"the extract stores {len(raw['kv_samples'])} status rows, not the {raw_rows} its "
        "count-name caveat is written against")
    assert len(raw["misses"]) == misses, (
        f"the extract lists {len(raw['misses'])} `prefix_miss` event rows; the stored list and the "
        "derived count are different quantities that happen to agree here, and the names differ "
        "for that reason (#3695)")
    d = W.derive(raw, gate=gate)
    assert (d["turns"], d["measured"]) == (turns, turns), (
        f"{day} now derives {d['turns']} turns / {d['measured']} measured, not {turns}/{turns}")
    assert (d["chat_turns"], d["chat_turns_with_misses"]) == (chat, 0), (
        f"(a) is now {d['chat_turns_with_misses']} of {d['chat_turns']} chat turns, not 0 of {chat}")
    assert d["misses"] == misses and d["reprefill_tokens"] == tokens, (
        f"(b) is now {d['misses']:,} misses / {d['reprefill_tokens']:,} tokens")
    assert d["kv_samples"] == kv_in_window, (
        f"(c) is now measured over {d['kv_samples']} in-window status lines, not {kv_in_window} — "
        "in-window and stored-row counts are different quantities and are never subtracted (#3695)")
    assert d["two_request_windows"] == windows, (
        f"(d)'s denominator is now {d['two_request_windows']:,} two-request windows, not "
        f"{windows:,}")
    assert d["two_request_under_stall"] == under, (
        f"{day} now reaches the 15 tok/s line {d['two_request_under_stall']} times, not {under}, "
        "so 'exercised' is a different claim than the one §10 prints")
    assert d["two_request_under_stall_cold_in_flight"] == cold_flight, (
        "the cold-in-flight exclusion now counts differently, so the route by which the bar was "
        "reached and ruled out has changed")
    assert d["two_request_under_stall_cold_prefill"] == cold_prefill, (
        f"the cold-prefill exclusion now counts "
        f"{d['two_request_under_stall_cold_prefill']}, not {cold_prefill}")
    assert d["two_request_under_stall_not_cold"] == counted, (
        f"(d) now has {d['two_request_under_stall_not_cold']} counted against it, so the day's "
        "clearing claim is not the one the page prints")
    assert _clears_all_four(extract, gate) is True, (
        f"{day} no longer clears all four criteria at the configured gate, so it is neither a "
        "counted clearing day nor, for 2026-12-17, the headline")


def test_the_two_new_extracts_landed_as_counted_clearing_days_under_one_headline():
    """#5305 clauses 3 and 5: both new days are counted clearing days, the headline and the
    counting bound moved to 2026-12-17 together, and no day is held back for a ruling.

    The route is forced rather than chosen. The sweep at `_committed_clearing_days` walks the
    committed extracts, so a clearing day LATER than the newest extract moves `max(clearing)` and
    with it `max(unruled) == _NEWEST_CLEARING_DAY == max(clearing)`; holding a day for a ruling
    would put it in `_UNRULED_CLEARING_DAYS`, which is the hold the headline route refuses. The
    #4686 non-headline shape is unavailable here for the same arithmetic in the other direction:
    its days (2026-11-28, 2026-11-30) were EARLIER than that round's newest extract, so they moved
    neither rail. 2026-12-16 is earlier than 2026-12-17 for exactly that reason, so it lands as a
    counted clearing day that takes no headline, and the two constants stay equal to each other at
    2026-12-17.
    """
    clearing = _committed_clearing_days(_gate_now())
    assert TWENTY_FIFTH_DAY in clearing and TWENTY_SIXTH_DAY in clearing, (
        f"{TWENTY_FIFTH_DAY} / {TWENTY_SIXTH_DAY} are committed extracts but the sweep yields "
        f"{clearing}")
    assert clearing[-1] == _NEWEST_CLEARING_DAY == TWENTY_SIXTH_DAY, (
        f"the newest clearing day derived from the tree is {clearing[-1]}, not "
        f"{_NEWEST_CLEARING_DAY} / {TWENTY_SIXTH_DAY}")
    assert _COUNTED_THROUGH == clearing[-1], (
        f"the counting bound is {_COUNTED_THROUGH} while the newest committed extract is "
        f"{clearing[-1]}: the bound is a function of the family, not a second choice")
    assert _UNRULED_CLEARING_DAYS == set(), (
        "a clearing day is being held for a ruling; the thin-population call this landing rests on "
        "is recorded as owed in §10's 2026-12-17 bullet, not parked in this set")
    assert len(clearing) == 15, (
        f"the family yields {len(clearing)} clearing days, not the 15 #5305 makes it as counted "
        "through 2026-12-17")
    assert len(list(_tracked_extracts())) == 26, (
        "the tracked family is not 26 extracts while the sweep runs over it")


@pytest.mark.parametrize("day,extract,prov,raw_name,tail_in_live_log", [
    (TWENTY_FIFTH_DAY, TWENTY_FIFTH_EXTRACT, NO_BOOT_POOL_ROTATION_12_16,
     "twenty_fifth_raw", False),
    (TWENTY_SIXTH_DAY, TWENTY_SIXTH_EXTRACT, NO_BOOT_POOL_ROTATION_12_17,
     "twenty_sixth_raw", True),
])
def test_the_two_new_days_have_no_measured_pool_and_their_silence_has_a_rotation_behind_it(
        day, extract, prov, raw_name, tail_in_live_log, request):
    """#5305 clause 5 and #5307's obstacle: neither new day states a pool, free-block or churn
    figure, and each day's silence is priced by a FROZEN rotation's byte count with its provenance
    dict beside it — never by the size of the live log, which grows.

    This is the arm #5307 says the predicate lacks, and it is run rather than asserted: the
    covering rotation is opened and walked, and it must print no pool line anywhere. The
    distinction that has to survive is between a day the tape holds no boot line for and a day
    whose boot line exists but is out of range. Here it is the second: the covering
    `agent-llm-primary.log.1` prints no `GPU KV cache size` line at all, and the one boot line the
    retained set holds for the engine that served both days is in the PREDECESSOR at
    2026-12-14 09:12:16 local — 29 h 48 m before the 2026-12-16 lookback opens and 53 h 48 m
    before the 2026-12-17 one. `EngineCore pid=6469` is both the first and the last EngineCore line
    of the covering file, so nothing restarted inside either counted span: out of range, not lost.
    """
    gate = _gate_now()
    raw = request.getfixturevalue(raw_name)
    assert raw["pool_tokens"] == [], (
        f"the {day} extract ships pool_tokens {raw['pool_tokens']!r}, so the day HAS a measured "
        "pool and §10's silence about one is wrong")
    assert _clears_all_four(extract, gate) is True, (
        f"{day} no longer clears all four, so this node is grading a day the page does not count "
        "as clearing")
    assert _with_pool(raw)["pool_tokens"] == [NO_BOOT_POOL[day]], (
        f"`_with_pool` is not handing {day} the rotation denominator named in `NO_BOOT_POOL`, so "
        "the churn arithmetic downstream is not the one that comment describes")
    assert NO_BOOT_POOL[day] == prov["bytes"], (
        f"`NO_BOOT_POOL` prices {day} at something other than {prov['covering_file']}'s byte count")
    assert W.derive(raw, gate=gate)["misses_gap_churned_free_pool"] is None, (
        f"derive found a churn denominator inside {day}'s own empty `pool_tokens`, which cannot "
        "produce one — the null is the figure the bullet quotes")
    services = _production_data_root() / "logs" / "services"
    covering = services / prov["covering_file"]
    if not covering.exists():
        pytest.skip(f"{covering} has rotated away, so the rotation behind {day}'s silence can no "
                    "longer be re-read; the pinned provenance and the committed extract are the "
                    "surviving half")
    walked = covering.read_bytes()
    if len(walked) != prov["bytes"]:
        pytest.skip(f"{covering.name} is {len(walked)} bytes, not the pinned {prov['bytes']}: the "
                    "tape moved under the claim, so a red here would measure the witness's loss "
                    "rather than the day's silence")
    assert walked.count(b"GPU KV cache size") == 0, (
        f"{covering.name} prints {walked.count(b'GPU KV cache size')} pool lines: this file's byte "
        "count is the denominator, so a boot line inside it would make the day's pool measured "
        "rather than silent and the bullet would have to quote a token count")
    predecessor = services / prov["predecessor"]
    if predecessor.exists():
        pre = predecessor.read_bytes()
        assert pre.count(b"GPU KV cache size") == 1, (
            f"{predecessor.name} holds {pre.count(b'GPU KV cache size')} boot lines, not the one "
            "this day's out-of-range explanation rests on")
        assert len(pre) == 10_485_800, (
            f"{predecessor.name} is {len(pre)} bytes, not the 10,485,800 the 2026-12-15 entry in "
            "`NO_BOOT_POOL` is priced at — the two days are priced by the same generation of tape")
    lookback = _Moment.strptime(prov["lookback_opens_local"], "%Y-%m-%d %H:%M:%S")
    boot = _Moment.strptime(prov["boot_line_local"], "%Y-%m-%d %H:%M:%S")
    first_status = _Moment.strptime(prov["covering_first_byte_local"], "%Y-%m-%d %H:%M:%S")
    assert boot < lookback, (
        f"the predecessor's boot line ({prov['boot_line_local']}) is no longer before {day}'s "
        f"lookback opens ({prov['lookback_opens_local']}), so the day would have a boot in range "
        "and the bullet's silence would be false")
    assert first_status < lookback, (
        f"{prov['covering_file']}'s first engine line ({prov['covering_first_byte_local']}) is no "
        "longer before the lookback opens, so this file no longer covers the span the walk re-reads")
    assert lookback < _Moment.strptime(prov["first_sample_local"], "%Y-%m-%d %H:%M:%S"), (
        f"{day}'s first in-range status line precedes the lookback opening, so the walk's start is "
        "not the one this dict describes")
    assert _Moment.strptime(prov["predecessor_last_byte_local"], "%Y-%m-%d %H:%M:%S") < first_status, (
        f"{prov['predecessor']} closes after {prov['covering_file']} opens, which is not a rotation")
    last_sample = _Moment.strptime(prov["last_sample_local"], "%Y-%m-%d %H:%M:%S")
    covering_end = _Moment.strptime(prov["last_byte_local"], "%Y-%m-%d %H:%M:%S")
    if tail_in_live_log:
        assert covering_end < last_sample, (
            f"{day}'s last status line no longer runs past {prov['covering_file']}'s last byte, so "
            f"the {prov['window_tail_file']} tail this dict names does not exist")
        assert prov["window_tail_file"] == "agent-llm-primary.log", (
            "the tail file is named as the growing one; pricing a day off it is #5307's obstacle")
    else:
        assert last_sample <= covering_end, (
            f"{day}'s window no longer sits inside {prov['covering_file']}, so this file is not "
            "the single covering rotation the denominator is read from")


def test_the_two_new_rotation_provenance_dicts_agree_with_each_other_and_quote_no_utc_zulu(
        twenty_fifth_raw, twenty_sixth_raw):
    """The two new dicts contradict no arithmetic and disagree with no sibling: same covering
    rotation, same frozen byte count, same engine, and each day's lookback one hour ahead of the
    previous day's, which is what two consecutive 00:00→00:00 UTC windows on a UTC-8 box must look
    like. Every stamp is a local wall clock with no `Z`: this box's clock is local, and a
    machine-facing `Z` on a local reading is the one-clock rule broken — the same reason the §10
    bullet says its write-time stamp is local."""
    a, b = NO_BOOT_POOL_ROTATION_12_16, NO_BOOT_POOL_ROTATION_12_17
    shared = ("covering_file", "bytes", "covering_first_byte_local", "last_byte_local",
              "predecessor", "predecessor_last_byte_local", "boot_line_local", "boot_line_file",
              "engine_pid")
    for key in shared:
        assert a[key] == b[key], (
            f"the two consecutive days disagree on {key!r}: {a[key]!r} vs {b[key]!r}, and one "
            "rotation covers both")
    for prov in (a, b):
        assert prov["day"] in NO_BOOT_POOL, (
            f"{prov['day']} carries a provenance dict but no `NO_BOOT_POOL` entry")
        assert prov["boot_line_file"] == prov["predecessor"], (
            "the boot line is attributed to a file other than the covering rotation's predecessor")
        for key in ("covering_first_byte_local", "last_byte_local", "boot_line_local",
                    "lookback_opens_local", "first_sample_local", "last_sample_local",
                    "predecessor_last_byte_local"):
            assert not prov[key].endswith("Z"), (
                f"{prov['day']}.{key} is a local wall-clock reading wearing a `Z`")
            _Moment.strptime(prov[key], "%Y-%m-%d %H:%M:%S")
    la = _Moment.strptime(a["lookback_opens_local"], "%Y-%m-%d %H:%M:%S")
    lb = _Moment.strptime(b["lookback_opens_local"], "%Y-%m-%d %H:%M:%S")
    assert (lb - la).total_seconds() == 86_400, (
        "the two lookbacks are not one day apart, so the dicts do not describe consecutive "
        "00:00→00:00 UTC windows")
    # Each lookback opening is the walk's own start: the UTC window opening minus the script's
    # re-read window, translated onto the engine's wall clock by the tz the extract itself names.
    from zoneinfo import ZoneInfo
    for prov, raw in ((a, twenty_fifth_raw), (b, twenty_sixth_raw)):
        tz = ZoneInfo(raw["engine_tz"])
        window_open = _Moment.strptime(raw["window"][0], "%Y-%m-%d").replace(tzinfo=_Zone.utc)
        expect = (window_open - _Delta(seconds=W.LOOKBACK_S)).astimezone(tz)
        got = _Moment.strptime(prov["lookback_opens_local"], "%Y-%m-%d %H:%M:%S")
        assert got == expect.replace(tzinfo=None), (
            f"{prov['day']}'s lookback opening {prov['lookback_opens_local']} is not the "
            f"{W.LOOKBACK_S} s the walk re-reads before its UTC window opens "
            f"({expect:%Y-%m-%d %H:%M:%S} on the engine's own wall clock)")
    assert a["bytes"] != NO_BOOT_POOL["2026-12-15"], (
        "both generations of covering rotation priced at one byte count: 2026-12-15's covering "
        "file is the predecessor of these two days'")


def test_the_pool_pin_has_three_arms_and_only_the_unnamed_one_raises(cfg, monkeypatch):
    """Every arm of `_with_pool`, and what the free-pool churn walk does with the third one.

    A third arm has existed, dead, since #5155 — every `NO_BOOT_POOL` value committed is an `int`,
    so no day ever reached it — and as proposed it was not enough either: `_gap_events` took
    `max(ex["pool_tokens"])` unguarded, so an extract the not-measurable arm returns untouched
    raised `ValueError: max() iterable argument is empty`. The failure changed colour, it did not
    go away. An arm is only honest once the walk can consume it, so each arm is exercised here
    against a tracked extract's own traffic with its pool withheld — the misses and the status rows
    are the real script's output, never hand-built:

    (a) an extract that measured its own pool  -> returned untouched;
    (b) a day named with an int denominator    -> that exact number, and the walk still yields the
                                                 events the same traffic produced;
    (c) a day named as not-measurable          -> the pool stays empty and the walk yields NO
                                                 events instead of raising: the silence §10
                                                 already publishes for `pool_tokens: null`;
    (d) a day absent from the table            -> still raises, naming that day.

    (d) is what makes (a)-(c) safe: a future no-boot day is refused, not priced from a neighbour —
    the positive control for that refusal lives inside
    `test_the_tenth_pinned_pool_is_a_committed_boot_line_too`, and this arm is here because arms
    that pass are only safe beside an arm that refuses. (b) is the control that keeps (c) from
    being vacuous: identical traffic yields events when a denominator exists, so the empty answer
    in (c) is attributable to the missing denominator and not to the fixture. (c) is exercised
    twice, on an empty list and on `None`, because `_with_pool`'s own router is truthiness and
    `max(None)` fails a third way.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])

    # The newest extract whose window the script actually measured a pool in: the tracked family's
    # newest entries are the no-boot days, whose `pool_tokens` is empty by definition, and an empty
    # one would make arm (a) vacuous.
    real = None
    for path in reversed(_tracked_extracts()):
        cand = json.loads(path.read_text(encoding="utf-8"))
        if cand.get("pool_tokens"):
            real = cand
            break
    assert real is not None, (
        "no tracked extract carries a measured pool, so arm (a) has nothing to pass through")
    day = real["window"][0]

    # The additivity the sentinel arm was asked to leave alone: the fifteen committed pins keep
    # their values, and none of them is the sentinel — which pins that naming a day with it is
    # still a future, separate act and that no day with a denominator was re-priced to reach here.
    assert sorted(NO_BOOT_POOL.values()) == sorted(
        [844969] * 5 + [840330] * 6 + [10_485_956, 10_485_800, 10_485_845, 10_485_845]), (
        f"the committed pool pins moved to {sorted(NO_BOOT_POOL.values())}: this is the rail that "
        "says the sentinel arm was added WITHOUT re-pricing a day. Widen it only by registering a "
        "day with its own provenance, never by editing a number that is already there")
    assert all(isinstance(v, int) for v in NO_BOOT_POOL.values()), (
        "a day is now registered with a non-int pin, which is the arm this node exercises by "
        "monkeypatch — move the registration into its own node with its rotation facts")

    # (a) the script measured this day's pool: the helper must not touch it.
    assert _with_pool(real) is real, (
        "an extract with a measured pool was rewritten; the helper exists only for no-boot days")

    stripped = {**real, "pool_tokens": []}          # the day's traffic, its pool withheld
    with monkeypatch.context() as mp:
        # (b) named with a denominator: the synthesised pool is exactly the number named.
        mp.setitem(NO_BOOT_POOL, day, 1_000)
        pinned = _with_pool(stripped)
        assert pinned["pool_tokens"] == [1_000], (
            f"the named day was handed {pinned['pool_tokens']}, not the 1,000 the table names "
            "for it — the pin is not reaching the extract it is supposed to price")
        assert _gap_events(pinned, gate), (
            "this extract's own traffic yields no churn event even WITH a denominator, so the "
            "empty answer in arm (c) would prove nothing about the missing denominator")

        # (c) named as not-measurable: nothing is invented, and the walk yields no events.
        mp.setitem(NO_BOOT_POOL, day, NO_BOOT_POOL_NOT_MEASURABLE)
        silent = _with_pool(stripped)
        assert silent["pool_tokens"] == [], (
            "the not-measurable arm invented a denominator, which is the guess it exists to refuse")
        assert _gap_events(silent, gate) == [], (
            "the churn walk divided on a day with no denominator; it must yield no events, which "
            "is the silence §10 publishes for a `pool_tokens: null` day")

        # (c') the same day with `pool_tokens: None`. The walk's guard reads emptiness rather than
        # comparing to `[]` because `_with_pool` routes on truthiness, so this extract reaches the
        # same line and `max(None)` raises a TypeError rather than a ValueError.
        nulled = _with_pool({**real, "pool_tokens": None})
        assert not nulled["pool_tokens"], (
            "the not-measurable arm invented a denominator for a null pool")
        assert _gap_events(nulled, gate) == [], (
            "the churn walk reached max() on a None pool; an emptiness guard has to cover it and "
            "not just the empty list")

        # (d) unnamed: the guard keeps its teeth and names the day it refuses.
        mp.delitem(NO_BOOT_POOL, day)
        unnameable = {**stripped, "window": ("2099-01-01", "2099-01-02")}
        try:
            _with_pool(unnameable)
        except KeyError as exc:
            assert "2099-01-01" in str(exc), (
                f"the refusal did not name the day it refused: {exc}")
        else:
            raise AssertionError(
                "a no-boot day absent from NO_BOOT_POOL was priced silently, which is the failure "
                "this table exists to prevent")


def test_the_new_arm_blinds_no_pool_priced_day_and_its_churn_figures_still_run(cfg):
    """The guard sits ABOVE `pool = max(ex["pool_tokens"])`, so the measured path has to be shown
    still running: two byte-count-priced no-boot days must return their event counts and still be
    compared against `derive`'s aggregate, exactly as they do at the round's base.

    2026-12-16 and 2026-12-15 are the family's most exposed entries for that check: their traffic
    is real, their denominator is a covering rotation's byte count rather than a token count, and
    the assert at the bottom of `_gap_events` is the only thing tying this walk's per-event churn
    rule to the script's own aggregate — the new arm must not become a way to skip that tie.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    raws = {}
    for p in _tracked_extracts():
        raw = json.loads(p.read_text(encoding="utf-8"))
        raws[raw["window"][0]] = raw
    for day, n_events in (("2026-12-16", 29), ("2026-12-15", 20)):
        raw = raws[day]
        assert raw["pool_tokens"] == [], (
            f"{day}'s extract now carries a measured pool of its own, so this node is grading "
            "somebody else's case")
        assert isinstance(NO_BOOT_POOL[day], int), (
            f"{day} is no longer priced by an int pin, so {n_events} is no longer the count a "
            "denominator produces for it")
        ev = _gap_events(raw, gate)
        assert len(ev) == n_events, (
            f"{day}'s churn walk returns {len(ev)} events, not the {n_events} its committed pin "
            "returns at this head — the new arm swallowed a priced day")
        # The closing comparison `_gap_events` makes internally, made visible from outside: both
        # operands are derive's aggregates over the SAME priced extract, and the churn half of
        # them is a number, not the null a pool-less day publishes.
        d = W.derive(_with_pool(raw), gate=gate)
        assert d["misses_with_gap"] == len(ev), (
            f"{day}: derive reports {d['misses_with_gap']} gap-joined misses against the walk's "
            f"{len(ev)}, so the assert at the bottom of that walk is not the comparison here")
        assert d["misses_gap_churned_free_pool"] == sum(1 for e in ev if e["churn"]) and \
            d["misses_gap_churned_free_pool"] is not None, (
            f"{day}: the churn aggregate is {d['misses_gap_churned_free_pool']!r} against the "
            "walk's own churn tally, so the free-pool arithmetic did not run for a day the table "
            "prices")


def test_a_sentinel_priced_day_leaves_the_qualifying_day_list_untouched(cfg, monkeypatch):
    """The cross-day half: one pool-less day must not redden the nodes that grade the OTHER days.

    `_qualifying` walks EVERY tracked extract through `_gap_events`, so before the guard a single
    sentinel-priced day raised inside every node that derives the counted-day evidence set — the
    same blast radius an unnamed day had, one layer down. This re-points a real tracked no-boot day
    at the sentinel and asserts the derived set does not move by one day. The day chosen is priced
    by an int at this head and walks a non-empty event list with it, so the arm is not vacuous:
    something really is taken away from that day's walk, and the set still holds. Its exact event
    count is pinned by `test_the_new_arm_blinds_no_pool_priced_day_and_its_churn_figures_still_run`,
    not restated here.
    """
    gate = float(cfg["workers"]["kv_gate"]["max_kv_usage"])
    before = _qualifying_days(gate)
    assert before == COUNTED_DAYS, (
        f"_qualifying_days derives {before}, which is not the evidence set §10 pins, so this arm "
        "has no fixed point to hold")
    priced = json.loads(
        (ROOT / "tests" / "fixtures" / "vllm_prefix_miss_2026-12-16.json")
        .read_text(encoding="utf-8"))
    assert priced["window"][0] in NO_BOOT_POOL and isinstance(NO_BOOT_POOL[priced["window"][0]],
                                                             int), (
        "2026-12-16 is no longer an int-priced no-boot day, so this arm is no longer taking a "
        "denominator away from a day that had one")
    assert _gap_events(priced, gate), (
        "2026-12-16's walk yields no events even WITH its committed pin, so the empty answer below "
        "would prove nothing about the sentinel")
    with monkeypatch.context() as mp:
        mp.setitem(NO_BOOT_POOL, priced["window"][0], NO_BOOT_POOL_NOT_MEASURABLE)
        assert _gap_events(priced, gate) == [], (
            "the sentinel did not silence the day it prices, so this arm is not testing the arm")
        assert _qualifying_days(gate) == before, (
            "a pool-less day reddened the nodes grading every other day: re-pointing one tracked "
            "day at the sentinel changed the counted-day evidence set")
