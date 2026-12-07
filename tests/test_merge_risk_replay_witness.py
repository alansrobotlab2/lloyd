"""#4933 clauses 1-4: the published replay witness is self-consistent.

#4834 step 3 asked for an artifact — the same replay over ≥ 90 days of rounds — and
step 4 was to be gated on it. The provisional pass that answered it existed only as
`/tmp/mr_*.py` plus 362 rows in tmpfs and was never published, so no reading could
settle the question and the owed ask expired silently (the 2026-11-19 rule). This
artifact is the published answer, and these nodes are the reason it can be trusted
without re-running the scorer:

* the pair is on disk at the #4809 convention path, and its `.md` header quotes its
  own `wc -l -c` for both files — the check that passes is against the real bytes, so
  a stale figure fails rather than a self-consistent lie;
* every figure in the `.md`'s TPR/FPR table is re-derived from the `.jsonl` rows
  alone, with no ledger read: the `.md` is a reading of the extract, not a second
  opinion (clause 3);
* the population bound is stated as a measurement (the tip dates, the count of rounds
  started in the window that have no held tip), because a `>= 90 days` window that
  inherits "68 d" from an earlier reading is the carried-forward sentence this loop
  keeps catching (clause 2);
* the per-rung cost table's arithmetic — shares, medians labelled against the
  live-only figure they replace, and the `lock_wait_s` coverage — re-derives from the
  merged ledger, whose 2-day `lock_wait_s` coverage is printed as a fraction of the
  `tests` rows it applies to, so it cannot read as a 90-day figure (clause 4).

Reads the live vault, so `live_vault` on the six witness nodes; takes ~2 s. The mark is
per-function as of #4941, not module-level: the clause-1 node added there reads only the
harness's own `front_matter`, and the gate runs `-m "not live_vault"`, so a clause pinned
only under a module-wide mark would be pinned in a file the gate never executes.
"""
import calendar
import json
import re
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "maintenance"))

from app.data_root import vault_root  # noqa: E402

#: The harness whose `publish` subcommand writes the artifact this file witnesses.
HARNESS = ROOT / "scripts" / "maintenance" / "merge_risk_replay.py"

import merge_risk_replay as MRR  # noqa: E402

#: The nine keys the published artifact's front matter carries, as read off the landed
#: `2026-12-06.4933-merge-risk-replay.md`. #4941 clause 3's comparison object: the
#: rendered block and the published one must agree on exactly this set.
NINE_KEYS = ("type", "timestamp", "item", "source_item", "artifact", "extracted_from",
             "producing_script", "tool", "measured_at")

#: #4834 step 3's positive class, as written: refused at a behaviour rung. The
#: provisional pass used {tests, review, static, preflight} instead and differed by
#: 13 tip-held rounds; the artifact uses this set and prints its count.
BEHAVIOUR = {"tests", "review", "canary_boot", "canary_smoke"}
#: The headline predictor step 4 was gated on.
PREDICTOR = "blast high OR cx high"
AXES = ("blast_radius", "complexity", "damage")
#: One row per tip-held round; `git for-each-ref refs/automod/rounds | wc -l` at the
#: capture was 1,701, and a row missing means the artifact's denominator is a claim.
MIN_ROWS = 1700


def _pair() -> tuple[Path, Path]:
    """The dated witness pair, newest first, in the vault this run can see."""
    data = vault_root() / "backlog" / "data"
    mds = sorted(data.glob("*.4933-merge-risk-replay.md"))
    if not mds:
        pytest.skip(f"no {data.name}/*.4933-merge-risk-replay.md published in this vault "
                    f"root; run merge_risk_replay.py publish")
    md = mds[-1]
    js = md.with_suffix(".jsonl")
    assert js.is_file(), f"{md.name} has no .jsonl beside it"
    return js, md


def _rows(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def _front_matter(md_text: str) -> dict:
    head = md_text.split("---", 2)[1]
    out = {}
    for line in head.splitlines():
        if ":" in line and not line.startswith(" "):
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip().strip("'\"")
    return out


def _fenced_yaml(block: str) -> dict:
    """`yaml.safe_load` over `---<block>---`, fed the way a reader feeds it.

    The slice between the two fences is what a front-matter reader hands the parser — the
    shape #4941's own reproducing command uses. `safe_load` over the whole fenced string
    is a different question: in a YAML stream a closing `---` opens a second document, so
    a well-formed block raises `ComposerError: expected a single document in the stream`
    for a reason that has nothing to do with the artifact. Asserting on the slice is what
    makes a red here mean the block is unparseable.
    """
    fenced = f"---\n{block}---\n"
    m = list(re.finditer(r"^---[ \t]*$", fenced, re.M))
    assert len(m) == 2, f"a rendered block must sit between exactly two `---` fences: {block!r}"
    fm = yaml.safe_load(fenced[m[0].end():m[1].start()])
    assert isinstance(fm, dict), f"safe_load over the fences gave {type(fm).__name__}, not a mapping"
    return fm


def test_the_front_matter_the_harness_emits_is_one_yaml_document():
    """#4941 clause 1: the `producing_script` line is one quoted scalar, nothing after it.

    The landed `2026-12-06.4933-merge-risk-replay.md` shipped with front matter that no
    YAML parser can read: the generator closed the quote after the bare path and left the
    parenthetical standing as bare prose, so line 8 carries two scalars and `safe_load`
    raises `expected <block end>, but found '<scalar>'` at line 8 column 62. It shipped
    green because the only reader of it in this file — `_front_matter` above, a
    `partition(":")` splitter that strips quotes — reads it happily. So this node does not
    use `_front_matter`; it renders the harness block and puts a parser on it.

    No vault read and no replay: `MRR.front_matter` is the callable #4941 clause 2 put
    behind `cmd_publish`, which is the only reason this is assertable at all, and the
    reason this file's `live_vault` mark moved off the module (the gate runs
    `-m "not live_vault"`).
    """
    block = MRR.front_matter("2026-12-06T21:34:08Z",
                            "backlog/data/2026-12-06.4933-merge-risk-replay.jsonl",
                            1701, 16)
    line = next((l for l in block.splitlines() if l.startswith("producing_script:")), None)
    assert line is not None, f"the rendered block has no producing_script line: {block!r}"
    m = re.fullmatch(r'producing_script: "([^"]*)"', line)
    assert m, (f'the line must be `producing_script: "<one scalar>"` with nothing between '
               f'the closing quote and the end of the line; the harness writes {line!r}')
    # The whole sentence is inside the scalar, so the value that reaches a reader still
    # carries the parenthetical the first draft had parked outside the quotes.
    assert m.group(1).startswith("scripts/maintenance/merge_risk_replay.py"), m.group(1)
    assert "(the file's own source is embedded below" in m.group(1), m.group(1)
    assert m.group(1).endswith("without the repo)"), m.group(1)

    # The YAML-level half: a trailing bare scalar is a ParserError, so a mapping back
    # whose `producing_script` is the whole quoted text is the proof, not the regex.
    assert _fenced_yaml(block)["producing_script"] == m.group(1)

    # One emitter only: the inline block inside `cmd_publish` that produced the bad bytes
    # is gone, so the key is spelled in exactly one place, inside `front_matter`.
    src = HARNESS.read_text(encoding="utf-8")
    body = src[src.index("def front_matter("):src.index("def cmd_publish(")]
    assert "producing_script:" in body
    assert src.count("producing_script:") == 1, (
        "a second `producing_script:` emitter is back outside `front_matter`, so the "
        "block this node parses is not the block `publish` writes")


def _epoch(iso: str) -> float:
    """Parse a UTC stamp as UTC.

    `measured_at` is written by `time.gmtime`, so parsing it with `mktime` (local)
    would silently shift every age by this box's 7 h offset and ask the artifact for a
    figure it does not and should not print.
    """
    return calendar.timegm(time.strptime(iso[:20], "%Y-%m-%dT%H:%M:%SZ"))


@pytest.mark.live_vault
def test_the_pair_is_the_shape_clause_1_describes():
    """Clause 1: dated pair, front matter, one row per tip-held round, named producer."""
    js, md = _pair()
    md_text = md.read_text(encoding="utf-8")
    fm = _front_matter(md_text)
    for key in ("type", "item", "source_item", "artifact", "extracted_from",
                "measured_at", "producing_script", "tool", "timestamp"):
        assert key in fm, f"{md.name} front matter has no {key!r}: {fm.keys()}"
    assert fm["item"] == "4933" and fm["source_item"] == "4834", fm
    assert fm["artifact"].endswith(".4933-merge-risk-replay.jsonl"), fm["artifact"]
    assert Path(fm["artifact"]).name == f"{md.stem}.jsonl", (fm["artifact"], md.name)
    assert fm["artifact"].startswith("backlog/data/"), fm["artifact"]
    # A UTC stamp, per the #4022 / #4262 one-clock ruling: a naive local stamp in a
    # machine-facing payload is read as UTC by every later reader.
    assert re.match(r"^'?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ'?$", fm["measured_at"]), fm
    assert re.match(r"^\d{4}-\d\d-\d\d\.4933-merge-risk-replay\.(md|jsonl)$", md.name), md.name

    rows = _rows(js)
    assert len(rows) >= MIN_ROWS, (f"{md.stem}.jsonl holds {len(rows)} rows; the capture "
                                   f"named 1,701 held tips")
    assert len({r["round_id"] for r in rows}) == len(rows), "duplicate round_id"
    for r in rows:
        assert re.match(r"^SM_\d{8}_\d{6}$", r["round_id"]), r["round_id"]
        for axis in AXES:
            assert r["bands"].get(axis) in ("low", "medium", "high"), (r, axis)
        assert isinstance(r["refused_behaviour"], bool), r
        assert set(r["behaviour_rungs_refused"]) <= BEHAVIOUR, r
        # The label must be the rung set, not a second opinion about it.
        assert r["refused_behaviour"] == bool(set(r["behaviour_rungs_refused"])
                                              & BEHAVIOUR), r
    assert "merge_risk_replay.py" in md_text, "the .md must name the producing script"
    assert "```python" in md_text, ("the .md carries the harness source inline: the "
                                    "provisional run's evidence lived only in tmpfs")


@pytest.mark.live_vault
def test_the_header_quotes_its_own_sizes_against_the_real_bytes():
    """Clause 1's `wc -l -c`: the quoted figures are re-measured, never re-quoted."""
    js, md = _pair()
    md_text = md.read_text(encoding="utf-8")
    # `wc` pads its columns to a common width, so once one figure is wider than the
    # other the separator is several spaces: the pattern allows whitespace, and a
    # single-space pattern would fail on the .md's own row but not the .jsonl's.
    m = re.search(r"wc -l -c \S*" + re.escape(js.name) +
                  r"\n(\d+)\s+(\d+) \S*" + re.escape(js.name), md_text)
    assert m, f"the .md header never quotes `wc -l -c {js.name}`"
    lines, raw = int(m.group(1)), int(m.group(2))
    j_bytes = js.stat().st_size
    j_lines = js.read_text(encoding="utf-8").count("\n")
    assert raw == j_bytes, f"header quotes {raw} B, the extract is {j_bytes} B"
    assert lines == j_lines, f"header quotes {lines} lines, the extract is {j_lines}"

    m = re.search(r"wc -l -c \S*" + re.escape(md.name) +
                  r"\n(\d+)\s+(\d+) \S*" + re.escape(md.name), md_text)
    assert m, f"the .md header never quotes its own `wc -l -c {md.name}`"
    # Self-quoted and resolved to a fixed point: the digits the file names for itself
    # are the digits a reader measures, `wc -l` included — which counts NEWLINES, not
    # lines, so the figure is the newline count and not newline count + 1. A header that
    # drifted is exactly the failure mode of a figure carried forward from a reading.
    assert int(m.group(1)) == md_text.count("\n"), (
        f"header quotes {m.group(1)} lines, `wc -l` says {md_text.count(chr(10))}")
    assert int(m.group(2)) == len(md_text.encode()), (
        f"header quotes {m.group(2)} B, the file is {len(md_text.encode())} B")


@pytest.mark.live_vault
def test_the_tpr_fpr_table_re_derives_from_the_rows_alone():
    """Clause 3: the .md's table is a function of the extract — no store read.

    Recomputed here from `bands` and `refused_behaviour` only. If the `.md`'s counts
    move away from these, the `.md` consulted a second source, and the step-3 verdict
    is no longer checkable by a reader who holds the pair.
    """
    js, md = _pair()
    md_text = md.read_text(encoding="utf-8")
    rows = _rows(js)
    pos = [r for r in rows if r["refused_behaviour"]]
    neg = [r for r in rows if not r["refused_behaviour"]]
    flag = lambda r: (r["bands"]["blast_radius"] == "high"  # noqa: E731
                      or r["bands"]["complexity"] == "high")
    kp, kn = sum(map(flag, pos)), sum(map(flag, neg))
    tpr, fpr = kp / len(pos), kn / len(neg)

    pat = re.compile(re.escape(PREDICTOR) +
                     r" \| ([\d.]+) \((\d+)/(\d+)\) \| \*\*([\d.]+)\*\* \((\d+)/(\d+)\) "
                     r"\| ([+\-][\d.]+) \|")
    m = pat.search(md_text)
    assert m, f"no {PREDICTOR!r} row in the .md's predictor table"
    got = dict(tpr=m.group(1), kp=m.group(2), np=m.group(3), fpr=m.group(4),
               kn=m.group(5), nn=m.group(6), sep=m.group(7))
    want = dict(tpr=f"{tpr:.3f}", kp=str(kp), np=str(len(pos)), fpr=f"{fpr:.3f}",
                kn=str(kn), nn=str(len(neg)), sep=f"{tpr - fpr:+.3f}")
    assert got == want, f"the .md's predictor row {got} is not the rows' {want}"
    assert m.group(4) == f"{fpr:.3f}", "the FPR must be printed, not implied"
    # The positive class is step 3's, and its size is stated rather than assumed.
    assert f"{len(pos):,} of the {len(rows):,}" in md_text or \
        f"{len(pos)} of the {len(rows)}" in md_text or \
        f"{len(pos):,} / {len(rows):,}" in md_text, \
        f"the .md never prints the positive count {len(pos)} of {len(rows)}"

    # And the per-axis tables, band by band, from the same rows.
    for axis in AXES:
        for band in ("low", "medium", "high"):
            b_pos = sum(1 for r in pos if r["bands"][axis] == band)
            b_neg = sum(1 for r in neg if r["bands"][axis] == band)
            if not (b_pos or b_neg):
                continue
            row = re.search(rf"\| {band} \| {b_pos} \| {b_neg} \| {b_pos + b_neg} "
                            rf"\| {b_pos / (b_pos + b_neg) * 100:.1f} % \|", md_text)
            assert row, (f"the .md's {axis} table has no {band!r} row for "
                         f"{b_pos} refused / {b_neg} not refused")


@pytest.mark.live_vault
def test_no_row_is_the_unknown_score_signature():
    """The trap this replay is built to avoid: an all-`unknown` score bands all-high.

    `band_of` puts `UNKNOWN` in the high bin, so a replay that handed `score()` a bare
    round id (rc=128, the ref grammar half of the method) would report every axis
    `high`, the OR predictor would fire on every round, and the table would read as a
    saturated signal instead of a broken call. The rows carry the raw values, so the
    signature is checkable: no measured diff, all three bands high.
    """
    js, _ = _pair()
    rows = _rows(js)
    bad = [r for r in rows
           if all(r["bands"][a] == "high" for a in AXES)
           and r["d1"] is None and r["moved"] is None and r["dmg"] == "unknown"]
    assert not bad, f"{len(bad)} row(s) look like `unknown_score`, not a measurement: " \
                    f"{[r['round_id'] for r in bad[:5]]}"
    assert all(r["no_base"] is False for r in rows), \
        "a row with no round_start base carries no diff to score"


@pytest.mark.live_vault
def test_the_coverage_bound_is_measured_from_the_rows_not_carried():
    """Clause 2: the window's bound is this artifact's own measurement.

    The oldest tip's date and the day count are recomputed here from the row stamps and
    the front-matter capture instant, with a half-day tolerance: `measured_at` is when
    the file was assembled, the last round finished ~20 min earlier and the ref listing
    happened ~30 min before that, so three defensible anchors sit inside an hour of each
    other and the artifact says which one it used. What this check exists to kill is a
    `.md` that inherited "68 d" from #4834's body — or from the triage reading — which
    the half-day tolerance still catches. Retention moves the bound every cycle, so the
    figure is the artifact's own or it is nobody's.
    """
    js, md = _pair()
    md_text = md.read_text(encoding="utf-8")
    rows = _rows(js)
    fm = _front_matter(md_text)
    captured = _epoch(fm["measured_at"])
    stamps = [r["tip_date"] for r in rows if r.get("tip_date")]
    assert len(stamps) == len(rows), "a row without a tip commit date"
    oldest = min(stamps)
    assert oldest[:10] in md_text, f"the .md never names the oldest tip date {oldest[:10]}"
    age_d = ((captured - time.mktime(time.strptime(oldest, "%Y-%m-%d %H:%M:%S %z")))
             / 86400)
    printed = [float(x) for x in re.findall(r"(\d+\.\d+) d old at capture", md_text)]
    assert printed, "the .md states no tip age with a fraction at all"
    assert min(abs(age_d - x) for x in printed) <= 0.5, (
        f"the .md prints tip ages {printed}, none of them within half a day of the "
        f"{age_d:.1f} d recomputed from the rows and `measured_at`")
    assert 40.0 <= age_d <= 90.0, f"tip age {age_d} d is outside any plausible bound"

    started = re.search(r"distinct rounds started in the 90-day window[^|]*\| ([\d,]+)",
                        md_text)
    unreplay = re.search(r"no replayable diff[^|]*\| ([\d,]+)", md_text)
    assert started and unreplay, "the .md states no started / no-replayable-diff counts"
    n_started = int(started.group(1).replace(",", ""))
    n_unreplay = int(unreplay.group(1).replace(",", ""))
    assert n_started - len(rows) == n_unreplay, (
        f"{n_started} started - {len(rows)} rows != {n_unreplay} unreplayable")
    # The bound is only worth publishing if the tips genuinely miss a large slice of
    # the window; here it is a hair under half of the rounds started inside it.
    assert n_unreplay >= n_started * 0.4, (
        f"only {n_unreplay} of {n_started} started rounds lack a retained tip, so the "
        f"coverage bound is not the constraint the .md claims it is")
    assert "90" in md_text and "held tips" in md_text and "landed history" in md_text, \
        "the .md must state that >= 90 days is held tips plus main's landed history"


@pytest.mark.live_vault
def test_the_cost_table_re_derives_and_the_lock_wait_split_states_its_coverage():
    """Clause 4: shares, the replaced median, and the queue/run split's denominator."""
    js, md = _pair()
    md_text = md.read_text(encoding="utf-8")
    total = re.search(r"Total gate seconds in the window: ([\d,]+) s", md_text)
    assert total, "no total gate-seconds line"
    total_s = float(total.group(1).replace(",", ""))
    rows = {}
    for line in md_text.splitlines():
        m = re.match(r"\| (\w+) \| (\d+) \| ([\d.]+) \| ([\d.]+) \| ([\d,]+) \| "
                     r"([\d.]+) % \|", line)
        if m:
            rows[m.group(1)] = dict(n=int(m.group(2)), total=float(m.group(5).replace(",", "")),
                                    share=float(m.group(6)))
    assert {"tests", "review"} <= set(rows), f"rung table missing a rung: {sorted(rows)}"
    for rung, d in rows.items():
        assert abs(d["total"] / total_s * 100 - d["share"]) < 0.15, \
            f"{rung}: {d['total']:,.0f} of {total_s:,.0f} is not {d['share']} %"
    assert rows["tests"]["share"] > rows["review"]["share"], \
        "tests must be the dominant rung or the re-aim finding is stale"

    # The median that replaces a live-only figure has to name the figure it replaces:
    # #4834 carried "median 1392 s" out of a live-file-only read, and a merged median
    # quoted without it reads as a drift rather than a correction.
    med = re.search(r"its merged median is\s*\*\*([\d,.]+) s\*\*\.? ?That replaces the "
                    r"\*\*([\d,.]+) s\*\*", md_text, re.IGNORECASE)
    assert med, "the tests median is not published against the live-only figure it replaces"
    merged_med, live_only = (float(g.replace(",", "")) for g in med.groups())
    assert merged_med < live_only, (
        f"merged median {merged_med} is not below the live-only {live_only} it replaces")

    lw = re.search(r"covers (\d+) of ([\d,]+) `tests` rows\*\*\s*\(([\d.]+) %\)",
                   md_text)
    assert lw, "no lock_wait_s coverage fraction over the tests row count"
    n, denom, pct = int(lw.group(1).replace(",", "")), int(lw.group(2).replace(",", "")), \
        float(lw.group(3))
    assert abs(n / denom * 100 - pct) < 0.15, f"{n}/{denom} is not {pct} %"
    assert n <= denom and denom == rows["tests"]["n"], (
        f"the split's denominator {denom} is not the tests row count {rows['tests']['n']}")
    assert n / denom < 0.10, (
        f"lock_wait_s now covers {n}/{denom}: the docstring's 'a 2-day sample' framing "
        f"is stale and the sentence must be re-measured, not inherited")
    assert "2-day sample" in md_text or re.search(r"\b\d+-day sample", md_text), \
        "the lock_wait split must name how many days of rows it actually covers"


@pytest.mark.live_vault
def test_the_rendered_front_matter_is_the_published_one_value_for_value(monkeypatch):
    """#4941 clause 3: nine keys in common, and every value unchanged but the quoting.

    The quoting fix must be quoting-only, so the published note is the comparison object
    and its values are re-read rather than transcribed — a copy here would drift the first
    time the replay ran again. `measured_at`, the artifact path, the held-tip count and
    the shard count are the four values `cmd_publish` interpolates, and all four are
    recovered out of the note itself, which makes this a like-for-like re-render of the
    same publish rather than a fresh one.

    `extracted_from` is the one value built from the harness's *environment*: it
    interpolates `MRR.REPO` and `MRR.STATE`, both read from `$MR4933_REPO` /
    `$LLOYD_AUTOMOD_STATE` at import, and the suite runs with `LLOYD_AUTOMOD_STATE` pointed
    at a basetemp (`/tmp/lloyd-test-state-*/automod`), so an unpinned render disagrees with
    the note about where the ledger lives and says nothing about the quoting. Both are
    therefore pinned to the paths the note itself names, recovered from the same template
    `front_matter` writes — which also pins that template's fixed prose, since a render
    that no longer reproduces the published sentence is precisely a value change.

    `_front_matter`, the lenient line splitter, stays the reader for the PUBLISHED note:
    its front matter does not parse today, and re-publishing it is the owed ask this item
    settles after landing. The node survives a re-publish because it compares values and
    treats quoting as explicitly non-comparable.
    """
    _, md = _pair()
    pub = _front_matter(md.read_text(encoding="utf-8"))
    t = re.fullmatch(
        r"(?P<repo>.+) at refs/automod/rounds/\* \((?P<tips>[\d,]+) held tips, scored "
        r"with the shipped merge_risk scorer\) plus (?P<state>.+)/promotions\.jsonl "
        r"and its promotions-archive-\*\.jsonl\.gz rotations",
        pub["extracted_from"])
    assert t, (f"the published extracted_from is not the sentence `front_matter` renders, "
               f"so the fixed half of the template already moved: {pub['extracted_from']!r}")
    monkeypatch.setattr(MRR, "REPO", Path(t["repo"]))
    monkeypatch.setattr(MRR, "STATE", Path(t["state"]))
    tips_n = int(t["tips"].replace(",", ""))
    n_shards = int(re.search(r"replay x(\d+) shards", pub["tool"]).group(1))
    fm = _fenced_yaml(MRR.front_matter(pub["measured_at"], pub["artifact"],
                                       tips_n, n_shards))

    # The tip count is recovered as an int and re-rendered through `_fmt`, so a
    # thousands-separator lost between the two readings would silently change the value
    # the note's own body cross-references.
    assert f"({tips_n:,} held tips" in fm["extracted_from"], (tips_n, fm["extracted_from"])
    assert set(fm) == set(pub) == set(NINE_KEYS), (
        f"rendered {sorted(fm)} vs published {sorted(pub)} vs the nine keys "
        f"{sorted(NINE_KEYS)}")
    assert len(fm) == 9 == len(pub), (len(fm), len(pub))
    for key in sorted(set(fm) - {"producing_script"}):
        assert str(fm[key]) == pub[key], (
            f"{key}: the rendered block says {fm[key]!r}, the published artifact says "
            f"{pub[key]!r} — only `producing_script` may differ")

    # The one value that did change differs in its quoting and nothing else: strip the
    # quote characters and the two must be the same sentence, and that sentence must
    # still name the script that wrote the artifact.
    unquote = lambda s: s.replace('"', "").replace("'", "")  # noqa: E731
    assert unquote(fm["producing_script"]) == unquote(pub["producing_script"]), (
        f"rendered {fm['producing_script']!r} is not the published "
        f"{pub['producing_script']!r} minus its quoting")
    assert fm["producing_script"].startswith("scripts/maintenance/merge_risk_replay.py"), \
        fm["producing_script"]
