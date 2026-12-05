#!/usr/bin/env python3
"""Offline eval: does an EM-fitted match probability re-rank the labelled head
better than the hand-weighted entity-merge score? (#4795)

`semantic-entity-resolution.py` orders its candidate pool with three constants
that nobody derived (:431):

    score = jacc * 3.0 + (1.0 if stem else 0.0) + min(shared, 10) * 0.3

with a selection floor drawn by hand (`DEFAULT_MIN_SCORE = 4.0`, :119). The
alternative this eval measures is the 1969 two-rate (Fellegi-Sunter) model that
Splink implements: for each field, learn how often it AGREES when two records
really are the same entity (`m`) and how often it agrees BY CHANCE (`u`), by
expectation maximization over the unlabelled pool, and rank by the
log-likelihood ratio log(m/u) — which has a frequency interpretation, so a
threshold can be stated as a probability instead of a guess.

**This script never touches the live selection path.** It reads two files the
resolution pass already writes and prints a number. `:431` and
`DEFAULT_MIN_SCORE` stay exactly as they are, the sweep's apply tiers stay as
they are, and adopting either arm into `select_candidates` is a separate ruling
on the number this reports (backlog #4795's owed checks).

What it can honestly measure, and what it cannot
------------------------------------------------
Every label in `semantic-verdicts-pairs.jsonl` is the incumbent LLM judge's own
verdict, and the pass only ever judges pairs the incumbent score put above the
floor. Measured at triage on 2026-12-03: 1,487 verdict rows, 1,447 of them still
regenerating in the newest candidate log (same 162 / related 949 / distinct 336,
40 unjoinable), and **zero** labels below the floor. So the incumbent's yield
inside the slice it already selects is 100 % by construction, and recall over
the pool is unmeasurable — the 105,320-pair tail carries no labels at all. The
question left standing is re-ranking quality *inside the labelled head*: AUC,
precision at a cut, and whether the learned probability means anything. The
report publishes that bias in `caveats` rather than burying it, because whether
it bounds or voids the conclusion is a ruling this script does not make.

Where the features come from, and why that changed (#4876)
-----------------------------------------------------------
A score needs a feature vector, and for the first month of this eval's life the
only place a pair's eight numbers survived was the DATED candidate log — a file
the retention sweep deletes at 30 days, and a file this script reads exactly one
of (the newest). Every judgment therefore had an expiry date: the cache spans
`judged_at` 2026-09-30 → 2026-12-02 while the oldest surviving log is 2026-11-04,
which is why the 2026-12-03 report already says `unjoined: 40` and why 28 of
those 40 were still living on borrowed time in a log that had not been swept yet.
Since #4876 the pass writes the vector into the verdict row itself, at judge
time, and this eval prefers it (`labels.from_cache`); the dated-log join is the
fallback for the 1,487 rows written before that change (`labels.from_log`). A row
carrying its features is also the only copy that survives, because
`semantic-verdicts-pairs.jsonl` is in the sweep's `MEMORY_GRAPH_HELD_NAMES` while
the logs are in its `MEMORY_GRAPH_DATED_GLOBS`.

The report is written under ONE name: `merge-matcher-eval-latest.json`. It used to
be written twice, once dated, which made the family unaged (no sweep pattern
matches `merge-matcher-eval-*`) while looking aged — and the baseline clause 6 of
#4876 pins is a literal in `tests/test_merge_matcher_eval.py`, never a re-read of
an artifact that can move or be deleted.

Usage
-----
    # writes merge-matcher-eval-latest.json (one name; see above)
    /home/alansrobotlab/lloyd/.venvs/lloyd/bin/python \
        scripts/memory/eval_merge_matcher.py

    # against a fixture pool, nowhere near live _pipeline data
    … scripts/memory/eval_merge_matcher.py --pool-dir /tmp/fixture \
        --out-dir /tmp/fixture-out --n-inits 3

    # the regression bar #4876 clause 6 states, against the live store: exits 1
    # and names the arm if any AUC moves more than 1e-4 off BASELINE_AUC
    … scripts/memory/eval_merge_matcher.py --check-baseline

Nothing here imports the resolution pass, its classifier or the kg store: the
pair dict the pass already writes (`jaccard`, `shares_stem`, `shared_neighbors`,
`deg_a`/`deg_b`, `facts_a`/`facts_b`) carries every feature the matcher needs,
so this is a reweighting of existing signals plus a fit. numpy only — no Splink,
no scipy, no sklearn, no GPU.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

#: The 2026-12-03 live run's three arm AUCs, as LITERALS, and the tolerance
#: `--check-baseline` enforces. Pinned in code rather than re-read from
#: `merge-matcher-eval-latest.json`, because that file is rewritten by every run
#: and the dated copy is going away (#4876 clause 4): a regression clause pointed
#: at a mutable artifact reads the next legitimate run as a regression.
#: `tests/test_merge_matcher_eval.py::BASELINE_2026_12_03` is the clause-6 record
#: and a test pins that the two agree.
BASELINE_AUC = {"incumbent": 0.566768, "learned": 0.533170,
                "degree_ablation": 0.514515}
BASELINE_AUC_TOL = 1e-4


def auc_drift(arms_auc: dict, baseline: dict | None = None,
              tol: float | None = None) -> dict:
    """Arms whose AUC is not within `tol` of the pinned baseline; empty means the
    run reproduces it.

    An arm that is absent, or whose AUC is None (a one-class holdout gives
    `auc_score` nothing to rank), counts as drift: an arm that stopped computing
    is exactly the regression worth catching, and None must never compare equal to
    a number.
    """
    baseline = BASELINE_AUC if baseline is None else baseline
    tol = BASELINE_AUC_TOL if tol is None else tol
    out: dict[str, dict] = {}
    for name, want in baseline.items():
        got = (arms_auc or {}).get(name)
        if got is None or abs(float(got) - want) > tol:
            out[name] = {"auc": got, "baseline": want,
                         "delta": None if got is None else round(float(got) - want, 6)}
    return out


ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.paths import PIPELINE_DIR  # noqa: E402
from eval.stats import wilson_ci  # noqa: E402

#: The pool directory the resolution pass writes into, and the report lands in.
POOL_DIR = PIPELINE_DIR / "memory-graph"
CANDIDATE_GLOB = "semantic-entity-candidates-*.jsonl"
VERDICT_CACHE_NAME = "semantic-verdicts-pairs.jsonl"
REPORT_STEM = "merge-matcher-eval"

# v2 (#4876): `labels` gains `from_cache` / `from_log` /
# `pairs_with_stored_features`, every scored row gains a `feat_source`, and
# `inputs.report_written_to` loses its `dated` key. Same numbers as v1 for any
# store whose rows carry no features.
SCHEMA = "lloyd.merge_matcher_eval.v2"
ITEM = 4795

#: The incumbent ordering, restated here ONLY so the two arms are scored on the
#: same footing. The live definition is `semantic-entity-resolution.py:431` and
#: this string is pinned against it by
#: tests/test_merge_matcher_eval.py::test_eval_touches_no_live_selection_path.
INCUMBENT_DEFINITION = "jaccard * 3.0 + (1.0 if shares_stem else 0.0) + min(shared_neighbors, 10) * 0.3"
INCUMBENT_FLOOR = 4.0
NEIGHBOR_CAP = 10
NEIGHBOR_WEIGHT = 0.3
#: A recomputed score may sit this far from the one the pass stored: the writer
#: rounds `score` to 3 decimals and rounds `jaccard` to 3 before multiplying it by
#: 3.0, so 0.0015 is the arithmetic ceiling and 0.002 is that with room.
SCORE_TOL = 0.002

#: Ordinal bands, the standard Fellegi-Sunter treatment of a continuous field.
#: A band edge is a LEFT-closed boundary; `np.digitize(..., right=False)` puts a
#: value in band i when edges[i] <= v < edges[i+1].
FEATURE_EDGES: dict[str, list[float]] = {
    "jaccard": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    "neighbor_count": [0.0, 1.0, 2.0, 3.0, 5.0, 10.0],
    "shares_stem": [0.0, 1.0],
    "facts_min": [0.0, 1.0, 2.0, 3.0, 5.0, 10.0],
    "facts_max": [0.0, 1.0, 3.0, 10.0, 30.0],
    "deg_min": [0.0, 1.0, 3.0, 10.0, 30.0, 100.0],
    "deg_max": [0.0, 1.0, 3.0, 10.0, 30.0, 100.0],
}
#: The degree-bias ablation (#4795 step 4): Dice of the neighbour sets, which
#: weights a rare shared neighbour higher than a shared hub, in place of the
#: capped raw count. Bands chosen around the same spread of evidence.
DICE_EDGES = [0.0, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0]
DICE_FEATURE = "neighbor_dice"

#: The features whose band index IS an agreement order, used only to name which
#: EM component is the match component (see `_em_one_fit`). `facts_*` and
#: `deg_*` are excluded on purpose: a bigger degree is a hub, not an agreement.
ANCHOR_CANDIDATES = ("jaccard", "shares_stem", "neighbor_count", DICE_FEATURE)

#: Four starts, and the spread across them is the reported number — EM on a pool
#: that is 98.6 % tail converges to a local optimum, so a single fit would be a
#: rumour. A uniform m/u start is a saddle (equal rates give weights equal to the
#: prior, which reproduces the marginals for both arms and never separates), so
#: every init breaks the symmetry with a Dirichlet draw for m and the pool's own
#: marginals for u.
INIT_PRIORS = [0.5, 0.2, 0.02, 0.005]
INIT_SEEDS = [7, 11, 13, 23]
DIRICHLET_ALPHA = 1.0
EM_MAX_ITER = 200
EM_TOL = 1e-7
#: Jeffreys smoothing: a band no pair falls in can never be estimated, and log(0)
#: in a likelihood ratio is a pair ranked at infinity.
SMOOTH = 0.5
#: The same floor again, this time on the rate the ARTIFACT carries, so a
#: re-read of the report can never divide into a zero it did not fit.
RATE_FLOOR = 1e-9
P_FLOOR = 1e-6

#: Calibration bands for the learned probability, and the affordable slice from
#: the item's step 3 (`--limit 2000` is what the weekly run actually buys).
CALIB_EDGES = [round(0.1 * i, 1) for i in range(11)]
DEFAULT_SLICE = 2000
#: How many per-pair rows travel in the report. On the live store the labelled
#: head is 1,447 pairs, so this only bites on a hand-built pool.
MAX_SCORED_PAIRS = 5000


# ---------------------------------------------------------------------------
# reading the two files
# ---------------------------------------------------------------------------

def read_jsonl(path: Path) -> tuple[list[dict], int]:
    """Rows and the count of lines that would not parse (counted, never dropped quietly)."""
    rows: list[dict] = []
    bad = 0
    if not path.exists():
        return rows, bad
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(rec, dict):
            rows.append(rec)
        else:
            bad += 1
    return rows, bad


def pair_key(a: str, b: str) -> tuple[str, str]:
    """The unordered name pair — the join key, so a/b order cannot cost a label."""
    return (a, b) if a <= b else (b, a)


def newest_candidate_log(pool_dir: Path) -> Path | None:
    """The newest dated candidate log by the DATE IN ITS NAME, not by mtime.

    The pass names the file with the UTC date it ran (`RUN_DATE`), and a run
    crossing midnight or a restored backup can carry an mtime newer than its own
    name; the name is the claim about which week's pool this is.
    """
    dated: list[tuple[str, Path]] = []
    for p in sorted(Path(pool_dir).glob(CANDIDATE_GLOB)):
        stem = p.name[len("semantic-entity-candidates-"):-len(".jsonl")]
        try:
            datetime.strptime(stem, "%Y-%m-%d")
        except ValueError:
            continue
        dated.append((stem, p))
    if not dated:
        return None
    return max(dated, key=lambda t: (t[0], str(t[1])))[1]


def load_verdicts(path: Path) -> tuple[dict[tuple[str, str], dict], dict]:
    """One verdict per unordered pair, the LAST row winning, plus inventory.

    The cache is append-only and `compact_verdict_cache` documents that file
    order is judgment order, so the newest row for a pair is the last one.
    """
    rows, bad = read_jsonl(path)
    by_pair: dict[tuple[str, str], dict] = {}
    missing_names = 0
    for rec in rows:
        a, b = rec.get("a"), rec.get("b")
        if not isinstance(a, str) or not isinstance(b, str) or not a or not b:
            missing_names += 1
            continue
        if a == b:
            continue
        by_pair[pair_key(a, b)] = rec
    stats = {
        "verdict_rows": len(rows),
        "unparseable_rows": bad,
        "rows_without_names": missing_names,
        "distinct_pairs": len(by_pair),
        # Rows counting toward `verdict_rows` (so including ones a later row for the
        # same pair supersedes) that carry their own feature vector — the #4876
        # progress meter: this only grows as judgments are made, and a pair with no
        # vector is one whose label still depends on a log the sweep deletes.
        "rows_with_stored_features": sum(1 for rec in rows
                                         if stored_feats(rec) is not None),
    }
    return by_pair, stats


# ---------------------------------------------------------------------------
# the join
# ---------------------------------------------------------------------------

def join_verdicts_to_pool(pool: list[dict], verdicts: dict[tuple[str, str], dict]
                          ) -> tuple[list[dict], dict, list[dict]]:
    """Attach a verdict to every pair the eval can put a feature vector on.

    Returns ``(joined, labels, unjoined)``. A pair is *joined* when its unordered
    name pair is in the verdict cache AND that row carries a verdict this eval can
    put on the binary target; the joined rows carry a `verdict`, a binary `y`
    (1 for `same`, 0 for `related` and `distinct`), and a `feat_source` saying
    where the eight numbers that get scored came from:

    * `cache` — the verdict row's own `feats` (#4876), which wins even when the
      pair is also in the pool. The vector is a snapshot of the graph AT JUDGE
      TIME, and the label is about that judgment: the pool is regenerated weekly,
      so `min(shared_neighbors, 10) * 0.3` would otherwise move the incumbent score
      of a pair nobody re-judged. The pool row still travels with it, so
      `stored_score_mismatches` can still check the log's own arithmetic.
    * `log` — the pre-#4876 path: the newest dated candidate log's row, which is
      every row written before the pass started storing features (all 1,487 of
      them as at 2026-12-04).

    Two kinds of verdict row score nothing, and they are counted apart because they
    mean different things. `unjoined` is a verdict with neither a usable stored
    vector nor a pair in the newest log: no feature vector exists, so scoring it
    would mean inventing one, and an unjoinable pair quietly filed as a negative is
    a free AUC point. A row whose verdict string is outside `same/related/distinct`
    is `pairs_with_unusable_verdict`: the judgment exists, the label simply does not
    answer this question. It is counted over the cache, not over the pool, since
    #4876 — a stored vector means the pair scores whether or not it still
    regenerates, so pool membership is no longer the right frame for it.
    """
    by_key = {pair_key(row["a"], row["b"]): row
              for row in pool
              if isinstance(row.get("a"), str) and isinstance(row.get("b"), str)
              and row["a"] != row["b"]}

    joined: list[dict] = []
    joined_keys: set[tuple[str, str]] = set()
    from_cache = 0
    unusable = 0
    for key, rec in sorted(verdicts.items()):
        verdict = str(rec.get("verdict", "")).strip().lower()
        if verdict not in ("same", "related", "distinct"):
            unusable += 1
            continue
        feats = stored_feats(rec)
        if feats is None:
            pool_row = by_key.get(key)
            if pool_row is None:
                # No vector of its own and no row in the log: NOTHING can be
                # scored, so it stays out of `joined_keys` and lands in `unjoined`
                # below. A pair marked joined here would be an unlabelled hole in
                # the matrix counted as a label.
                continue
            feats = {k: pool_row[k] for k in PAIR_FEATURE_KEYS if k in pool_row}
            source = "log"
        else:
            from_cache += 1
            source = "cache"
        joined.append({**feats, "a": key[0], "b": key[1], "verdict": verdict,
                       "y": 1 if verdict == "same" else 0, "feat_source": source})
        joined_keys.add(key)

    per_class = {"same": 0, "related": 0, "distinct": 0}
    for row in joined:
        per_class[row["verdict"]] += 1
    from_log = len(joined) - from_cache

    unjoined = [{"a": k[0], "b": k[1], "verdict": v.get("verdict")}
                for k, v in sorted(verdicts.items())
                if k not in joined_keys and str(v.get("verdict", "")).strip().lower()
                in ("same", "related", "distinct")]
    labels = {
        "joined": per_class,
        "joined_total": len(joined),
        # Where the scored features came from (#4876). `from_cache` can only grow:
        # every verdict row that carries its own vector stops depending on a file
        # the retention sweep deletes at 30 days. `unjoined` is what is left.
        "from_cache": from_cache,
        "from_log": from_log,
        "pairs_with_stored_features": sum(1 for v in verdicts.values()
                                          if stored_feats(v) is not None),
        "unjoined": len(unjoined),
        "pairs_with_unusable_verdict": unusable,
        "positives": per_class["same"],
        "negatives": per_class["related"] + per_class["distinct"],
        "binary_target": {
            "positive": "same",
            "negative": ["related", "distinct"],
            "note": "one target for both arms; `related` is a negative because "
                    "the pass proposes no merge for it, exactly like `distinct`",
        },
    }
    return joined, labels, unjoined


# ---------------------------------------------------------------------------
# features
# ---------------------------------------------------------------------------

def band_edges(*, use_dice: bool = False) -> dict[str, list[float]]:
    """The ordinal edges in force for one arm's feature set."""
    edges = dict(FEATURE_EDGES)
    if use_dice:
        edges.pop("neighbor_count")
        edges[DICE_FEATURE] = DICE_EDGES
    return edges


def band_counts(*, use_dice: bool = False) -> dict[str, int]:
    """How many bands each feature can take, fixed by the EDGES and not by the data.

    `np.digitize` over `len(edges) - 1` boundaries returns `0 .. len(edges) - 1`,
    so the state space is `len(edges)`. Deriving it from the data instead is a
    latent index error: the rates are fitted on the UNLABELLED pool, and a band
    that only the labelled head occupies (`shared_neighbors >= 10`, the top band,
    when no unlabelled pair reaches it) would then have no rate row and
    `em_apply` would index past the end of the vector it was handed.
    """
    return {name: len(edges) for name, edges in band_edges(use_dice=use_dice).items()}


def _num(row: dict, key: str, default: float = 0.0) -> float:
    v = row.get(key, default)
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


#: The eight per-pair numbers `select_candidates` computes and the judge saw
#: before it ruled. #4876 has the pass store them on the verdict row under
#: `feats`; this is the contract the reader enforces, and a vector missing ANY of
#: them is not a feature row. The names are duplicated rather than shared: the
#: writer, `scripts/memory/semantic-entity-resolution.py`, has hyphens in its
#: filename and so cannot be loaded from here as a module.
#: `tests/test_semantic_verdict_features.py` pins the two tuples against each
#: other so a rename on one side fails a test instead of silently leaving the
#: other side reading nothing.
PAIR_FEATURE_KEYS = ("jaccard", "shares_stem", "shared_neighbors",
                     "deg_a", "deg_b", "facts_a", "facts_b", "score")


def stored_feats(verdict: dict):
    """The feature vector a verdict row carries, or None when it carries none.

    #4876 stores the vector at judge time because the dated candidate log — the
    only other place these eight numbers existed, and the only one this eval reads
    — is deleted at 30 days while the verdict cache is held by the same sweep.
    Reading it back is deliberately strict: every key present and numeric
    (`shares_stem` bool-or-numeric), or this returns None and the caller falls
    back to the log join. A half-vector scored as a feature row would be a free
    AUC point bought by inventing a term, the same error as scoring a pair the
    join cannot reach.

    A bool in a numeric slot is refused rather than coerced: `True` passes for `1`
    in Python, so a stray boolean in `deg_a` would read as a degree instead of
    failing.
    """
    raw = verdict.get("feats")
    if not isinstance(raw, dict):
        return None
    out: dict[str, object] = {}
    for key in PAIR_FEATURE_KEYS:
        if key not in raw:
            return None
        val = raw[key]
        if key == "shares_stem":
            if not isinstance(val, (bool, int, float)):
                return None
            out[key] = bool(val)
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        out[key] = float(val)
    return out


def dice_neighbors(row: dict) -> float:
    """2 * shared / (deg_a + deg_b) — the degree-normalized neighbour score.

    The raw capped count is degree-biased in exactly the way Dice corrects: two
    200-edge hubs that share 10 neighbours are a weaker signal than two 5-edge
    leaves that share 3. A pair with no edges at all has no evidence either way,
    so it scores 0.0 rather than 0/0.
    """
    shared = _num(row, "shared_neighbors")
    deg_sum = _num(row, "deg_a") + _num(row, "deg_b")
    if deg_sum <= 0:
        return 0.0
    return 2.0 * shared / deg_sum


def incumbent_score(row: dict) -> float:
    """The hand-weighted ordering, recomputed from the pair's own features."""
    return (_num(row, "jaccard") * 3.0
            + (1.0 if row.get("shares_stem") else 0.0)
            + min(_num(row, "shared_neighbors"), NEIGHBOR_CAP) * NEIGHBOR_WEIGHT)


def incumbent_dice_score(row: dict) -> float:
    """The same shape with the neighbour term put on Dice.

    The term's weight is not invented: `min(shared, 10) * 0.3` is capped at 3.0,
    so `dice * 3.0` gives the normalised score the same maximum contribution the
    raw count could ever make.
    """
    return (_num(row, "jaccard") * 3.0
            + (1.0 if row.get("shares_stem") else 0.0)
            + min(dice_neighbors(row), 1.0) * 3.0)


def stored_score_mismatches(pool: list[dict]) -> int:
    """Pool rows whose stored `score` is not what the live formula gives its features.

    The pass writes `score` alongside the features it was computed from, both
    rounded to 3 decimals, so a faithful row can differ from a recomputation by at
    most `3 * 0.0005 = 0.0015`; `SCORE_TOL` is that bound with room. A row past it
    means the log and the formula have come apart — which is the failure mode this
    whole eval would otherwise hide, because the incumbent arm is recomputed from
    the features and a silently-changed writer would leave the stored column
    describing a score nobody applies any more.
    """
    bad = 0
    for row in pool:
        if "score" not in row:
            continue
        try:
            stored = float(row["score"])
        except (TypeError, ValueError):
            bad += 1
            continue
        if abs(stored - incumbent_score(row)) > SCORE_TOL:
            bad += 1
    return bad


def feature_bands(rows: list[dict], *, use_dice: bool = False) -> dict[str, np.ndarray]:
    """Ordinal band index per feature for the whole row list, at once."""
    n = len(rows)
    cols: dict[str, np.ndarray] = {
        "jaccard": np.array([_num(r, "jaccard") for r in rows], dtype=float),
        "neighbor_count": np.array([_num(r, "shared_neighbors") for r in rows], dtype=float),
        "shares_stem": np.array([1.0 if r.get("shares_stem") else 0.0 for r in rows]),
        "facts_min": np.array([min(_num(r, "facts_a"), _num(r, "facts_b")) for r in rows]),
        "facts_max": np.array([max(_num(r, "facts_a"), _num(r, "facts_b")) for r in rows]),
        "deg_min": np.array([min(_num(r, "deg_a"), _num(r, "deg_b")) for r in rows]),
        "deg_max": np.array([max(_num(r, "deg_a"), _num(r, "deg_b")) for r in rows]),
    }
    if use_dice:
        cols["neighbor_dice"] = np.array([dice_neighbors(r) for r in rows])
    edges = band_edges(use_dice=use_dice)
    counts = band_counts(use_dice=use_dice)
    out: dict[str, np.ndarray] = {}
    for name, values in edges.items():
        idx = np.digitize(cols[name], np.array(values[1:], dtype=float), right=False)
        out[name] = np.clip(idx, 0, counts[name] - 1)
    assert len(out) == len(edges) and all(len(v) == n for v in out.values())
    return out


# ---------------------------------------------------------------------------
# the EM fit
# ---------------------------------------------------------------------------

def _marginals(bands: dict[str, np.ndarray], counts: dict[str, int]) -> dict[str, np.ndarray]:
    """The pool's own per-feature band distribution, which seeds every `u`."""
    out = {}
    for name, idx in bands.items():
        nb = counts[name]
        hist = np.bincount(idx, minlength=nb).astype(float)[:nb]
        out[name] = (hist + SMOOTH) / (hist.sum() + SMOOTH * nb)
    return out


def _rates_to_list(values: np.ndarray) -> list[float]:
    """Round for the artifact and floor away from zero, in one place.

    A band no pair ever falls in estimates to `SMOOTH / (SMOOTH * nb)`, never 0.0,
    but a rate that rounds to 0.0 would make `em_apply` print `-inf` into a
    log-likelihood ratio and rank that pair at infinity. Rounding here rather than
    at print time is also what makes the fit's own AUC and the arm's AUC the same
    number: both read the one stored vector.
    """
    return [max(round(float(x), 9), RATE_FLOOR) for x in values]


def _posterior(p: float, m: dict[str, list[float]], u: dict[str, list[float]],
               bands: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """(log-likelihood ratio, match probability) for `bands` under one rate set."""
    n = len(bands[sorted(bands)[0]]) if bands else 0
    llr = np.zeros(n)
    for nm in sorted(bands):
        llr += np.log(np.array(m[nm], dtype=float))[bands[nm]] \
            - np.log(np.array(u[nm], dtype=float))[bands[nm]]
    z = np.log(p) - np.log1p(-p) + llr
    return llr, 1.0 / (1.0 + np.exp(-z))


def _em_one_fit(bands: dict[str, np.ndarray], p0: float, seed: int,
                u0: dict[str, np.ndarray], counts: dict[str, int]) -> dict:
    """One Fellegi-Sunter EM run over ordinal bands.

    Naive independence across features; `m` and `u` re-estimated from the E-step
    posterior by weighted band counts, the match prior `p` from the mean posterior.
    Returns the fitted rates, the per-pair log-likelihood ratio and probability,
    and the data log-likelihood EM was maximising.
    """
    names = sorted(bands)
    n = len(bands[names[0]]) if names else 0
    rng = np.random.default_rng(seed)
    m = {nm: rng.dirichlet(np.full(counts[nm], DIRICHLET_ALPHA)) for nm in names}
    u = {nm: u0[nm].copy() for nm in names}
    p = min(max(p0, P_FLOOR), 1.0 - P_FLOOR)
    w = np.full(n, p)

    loglik = float("nan")
    iterations = 0
    for it in range(EM_MAX_ITER):
        iterations = it + 1
        if n == 0:
            break
        logm = np.zeros(n)
        logu = np.zeros(n)
        for nm in names:
            logm += np.log(m[nm])[bands[nm]]
            logu += np.log(u[nm])[bands[nm]]
        z = np.log(p) - np.log1p(-p) + logm - logu
        w_new = 1.0 / (1.0 + np.exp(-z))
        p_new = float(np.clip(w_new.mean(), P_FLOOR, 1.0 - P_FLOOR))
        for nm in names:
            idx = bands[nm]
            nb = counts[nm]
            cm = np.bincount(idx, weights=w_new, minlength=nb)[:nb] + SMOOTH
            cu = np.bincount(idx, weights=1.0 - w_new, minlength=nb)[:nb] + SMOOTH
            m[nm] = cm / cm.sum()
            u[nm] = cu / cu.sum()
        moved = float(np.max(np.abs(w_new - w)))
        w = w_new
        p = p_new
        lm = np.zeros(n)
        lu = np.zeros(n)
        for nm in names:
            lm += np.log(m[nm])[bands[nm]]
            lu += np.log(u[nm])[bands[nm]]
        loglik = float(np.sum(np.logaddexp(np.log(p) + lm, np.log1p(-p) + lu)))
        if moved < EM_TOL:
            break

    stored_m = {nm: _rates_to_list(m[nm]) for nm in names}
    stored_u = {nm: _rates_to_list(u[nm]) for nm in names}
    # Label-switching: the mixture log(p)N_m + log(1-p)N_u is exactly invariant
    # under (p, m) <-> (1-p, u), so nothing in the pool can tell EM which component
    # is "same entity", and a Dirichlet start lands on either one. Fellegi-Sunter
    # supplies the missing assumption — agreement on a field is evidence of a match
    # — so the component that concentrates on the AGREEMENT end of the ordered
    # fields is named `m` here, deterministically, whatever orientation EM
    # converged to. Degree and fact counts are deliberately absent from the
    # anchor: a 200-edge end of a pair is a hub, not an agreement, and letting
    # them vote is how a fit names the tail the match component and publishes an
    # AUC of 0.0.
    anchor = [nm for nm in ANCHOR_CANDIDATES if nm in stored_m]
    agree = sum(float(np.dot(np.arange(len(stored_m[nm])),
                             np.array(stored_m[nm]) - np.array(stored_u[nm])))
                for nm in anchor)
    if agree < 0.0:
        stored_m, stored_u = stored_u, stored_m
        p = 1.0 - p
        agree = -agree
    llr, prob = _posterior(p, stored_m, stored_u, bands)
    return {
        "prior": p,
        "agreement_anchor": round(agree, 6),
        "m": stored_m,
        "u": stored_u,
        "llr": llr,
        "prob": prob,
        "loglik": loglik,
        "iterations": iterations,
    }


def em_fit(bands: dict[str, np.ndarray], *, n_inits: int = 4,
           use_dice: bool = False) -> dict:
    """Fit the two-rate model from several starts; keep the best-likelihood one.

    The reported arm is the init with the highest log-likelihood, and the
    max-min AUC spread across every init is reported beside it, because a single
    fit on a 98.6 %-tail pool hides the size of the local optimum. Three starts is
    the item's floor, and four are run: a uniform m/u start is a saddle (equal
    rates make every posterior equal to the prior, which regenerates the same
    marginals for both arms and never separates), so each start breaks the
    symmetry with a Dirichlet draw for `m` over the pool's own marginals for `u`.
    """
    if n_inits < 3:
        raise ValueError("the item requires at least 3 initializations")
    counts = band_counts(use_dice=use_dice)
    if sorted(bands) != sorted(counts):
        raise ValueError("band set does not match the feature set in force")
    u0 = _marginals(bands, counts)
    fits = [_em_one_fit(bands, p0=INIT_PRIORS[i % len(INIT_PRIORS)],
                        seed=INIT_SEEDS[i % len(INIT_SEEDS)], u0=u0, counts=counts)
               for i in range(n_inits)]
    best_i = int(np.argmax([f["loglik"] for f in fits]))
    return {"fits": fits, "best": fits[best_i], "best_init": best_i,
            "logliks": [f["loglik"] for f in fits],
            "n_inits": n_inits,
            "priors": [INIT_PRIORS[i % len(INIT_PRIORS)] for i in range(n_inits)],
            "seeds": [INIT_SEEDS[i % len(INIT_SEEDS)] for i in range(n_inits)]}


def em_apply_both(fit: dict, bands: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """(log-likelihood ratio, match probability) for a held-out row set.

    A different row set, deliberately: the fit sees only the unlabelled pool, and
    the labelled head is scored by the model fitted outside it.
    """
    return _posterior(fit["prior"], fit["m"], fit["u"], bands)


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------

def _avg_ranks(values: np.ndarray) -> np.ndarray:
    order = np.argsort(values, kind="mergesort")
    srt = values[order]
    ranks = np.empty(len(values), dtype=float)
    i, rank = 0, 1.0
    while i < len(srt):
        j = i
        while j + 1 < len(srt) and srt[j + 1] == srt[i]:
            j += 1
        ranks[order[i:j + 1]] = (rank + rank + (j - i)) / 2.0
        rank += (j - i + 1)
        i = j + 1
    return ranks


def auc_score(y: np.ndarray, scores: np.ndarray) -> float | None:
    """Mann-Whitney AUC with mid-ranks for ties. None when one class is absent."""
    y = np.asarray(y).astype(int)
    scores = np.asarray(scores, dtype=float)
    n_pos = int(y.sum())
    n_neg = int(len(y)) - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = _avg_ranks(scores)
    return (float(ranks[y == 1].sum()) - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def precision_at(rows: list[dict], scores: np.ndarray, cut: int) -> dict:
    """Precision of the top `cut` rows, with the Wilson interval on it.

    Ties are broken on the pair's names so the same input always selects the
    same set: an eval whose cut can shuffle is not reproducible.
    """
    n = len(rows)
    cut = int(min(max(cut, 0), n))
    order = sorted(range(n), key=lambda i: (-float(scores[i]), str(rows[i].get("a")),
                                           str(rows[i].get("b"))))
    picked = order[:cut]
    y = np.array([rows[i]["y"] for i in picked], dtype=int)
    k = int(y.sum())
    lo, hi = wilson_ci(k, cut) if cut else (0.0, 0.0)
    return {
        "cut": cut,
        "n_same_in_cut": k,
        "precision": round(k / cut, 6) if cut else None,
        "wilson_95": [round(lo, 6), round(hi, 6)],
        "prevalence_overall": round(float(np.mean([r["y"] for r in rows])), 6) if n else None,
    }


def calibration_table(rows: list[dict], prob: np.ndarray,
                      edges: list[float] = CALIB_EDGES) -> dict:
    """Observed `same` rate per learned-probability band, with Wilson on each.

    A ranking score can win an AUC and still be meaningless as a probability;
    this table is what a threshold like Zein's 0.95 / 0.5 would have to be read
    against, and it is the artifact the auto-apply ruling needs (#990).
    """
    bands = []
    abs_err = 0.0
    n_scored = 0
    for lo, hi in zip(edges[:-1], edges[1:]):
        is_last = hi == edges[-1]
        mask = (prob >= lo) & ((prob <= hi) if is_last else (prob < hi))
        n = int(mask.sum())
        k = int(sum(rows[i]["y"] for i in range(len(rows)) if mask[i])) if n else 0
        rate = round(k / n, 6) if n else None
        if n:
            mid = (lo + hi) / 2.0
            abs_err += abs(rate - mid) * n
            n_scored += n
            wlo, whi = wilson_ci(k, n)
        else:
            wlo = whi = None
        bands.append({
            "band": f"{lo:.1f}-{hi:.1f}",
            "n": n,
            "n_same": k,
            "observed_same_rate": rate,
            "band_midpoint": round((lo + hi) / 2.0, 3),
            "wilson_95": [round(wlo, 6), round(whi, 6)] if n else None,
        })
    return {
        "edges": edges,
        "bands": bands,
        "expected_calibration_error": round(abs_err / n_scored, 6) if n_scored else None,
        "n_scored": n_scored,
    }


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------

def _round_auc(a: float | None) -> float | None:
    return round(a, 6) if a is not None else None


def _delta(a: float | None, b: float | None) -> float | None:
    return round(a - b, 6) if a is not None and b is not None else None


def _auc_spread(fits: list[dict], y: np.ndarray, holdout_bands: dict[str, np.ndarray]) -> dict:
    """AUC of each initialization on the LABELLED holdout, and the spread across them.

    Not the AUC over the fit set: every init sees the same 105k-pair tail, so a
    fit-set number would be near-identical by construction and would report a
    convergence detail as if it were the risk the item asked about — which init
    you happen to land on changes the ranking you would ship.
    """
    aucs = [auc_score(y, _posterior(f["prior"], f["m"], f["u"], holdout_bands)[0])
            for f in fits]
    present = [a for a in aucs if a is not None]
    return {
        "inits": len(fits),
        "aucs": [round(a, 6) if a is not None else None for a in aucs],
        "min": round(min(present), 6) if present else None,
        "max": round(max(present), 6) if present else None,
        "max_minus_min": round(max(present) - min(present), 6) if present else None,
    }


def _slice_stats(pool: list[dict], slice_size: int) -> dict:
    scores = sorted((incumbent_score(r) for r in pool), reverse=True)
    above = sum(1 for s in scores if s >= INCUMBENT_FLOOR)
    n = len(scores)
    at_rank = None
    if n >= slice_size:
        at_rank = round(scores[slice_size - 1], 6)
    return {
        "pairs": n,
        "incumbent_floor": INCUMBENT_FLOOR,
        "above_floor": above,
        "above_floor_share": round(above / n, 6) if n else None,
        "tail_share": round(1.0 - above / n, 6) if n else None,
        "max_score": round(scores[0], 6) if scores else None,
        "slice_size": slice_size,
        "incumbent_score_at_slice_rank": at_rank,
    }


def build_report(*, pool_dir: Path, verdict_cache: Path | None = None,
                 candidate_log: Path | None = None,
                 slice_size: int = DEFAULT_SLICE, n_inits: int = 4) -> dict:
    """Measure both arms over the joined labelled head. Pure read; writes nothing."""
    pool_dir = Path(pool_dir)
    vc_path = Path(verdict_cache) if verdict_cache else pool_dir / VERDICT_CACHE_NAME
    log_path = candidate_log or newest_candidate_log(pool_dir)

    report: dict = {
        "schema": SCHEMA,
        "item": ITEM,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "inputs": {
            "pool_dir": str(pool_dir),
            "candidate_log": str(log_path) if log_path else None,
            "verdict_cache": str(vc_path),
            "incumbent_score": INCUMBENT_DEFINITION,
            "incumbent_floor": INCUMBENT_FLOOR,
        },
        "live_selection_path_changed": False,
        "apply_tiers_changed": False,
    }
    if log_path is None:
        report["error"] = f"no dated {CANDIDATE_GLOB} under {pool_dir}"
        report["labels"] = {"joined": {"same": 0, "related": 0, "distinct": 0},
                            "joined_total": 0, "unjoined": 0}
        return report

    pool, pool_bad = read_jsonl(log_path)
    verdicts, vstats = load_verdicts(vc_path)
    joined, labels, unjoined = join_verdicts_to_pool(pool, verdicts)
    labels.update(vstats)
    labels["unjoined_pairs"] = unjoined[:50]
    labels["unjoined_pairs_shown"] = min(len(unjoined), 50)
    report["pool"] = _slice_stats(pool, slice_size)
    report["pool"]["unparseable_rows"] = pool_bad
    report["pool"]["stored_score_mismatches"] = stored_score_mismatches(pool)
    report["labels"] = labels

    y = np.array([r["y"] for r in joined], dtype=int)
    n_labelled = len(joined)

    # --- fit set: the unlabelled pool, so the holdout is never in the fit ------
    labelled_keys = {pair_key(r["a"], r["b"]) for r in joined}
    unlabelled = [r for r in pool if pair_key(r["a"], r["b"]) not in labelled_keys
                  and isinstance(r.get("a"), str) and isinstance(r.get("b"), str)]
    fit = em_fit(feature_bands(unlabelled), n_inits=n_inits)
    fit_dice = em_fit(feature_bands(unlabelled, use_dice=True),
                      n_inits=n_inits, use_dice=True)

    # --- score the labelled head with the model fitted outside it --------------
    lab_bands = feature_bands(joined)
    lab_bands_dice = feature_bands(joined, use_dice=True)
    llr_learned, prob_learned = em_apply_both(fit["best"], lab_bands)
    llr_dice, _prob_dice = em_apply_both(fit_dice["best"], lab_bands_dice)
    inc = np.array([incumbent_score(r) for r in joined], dtype=float)
    inc_dice = np.array([incumbent_dice_score(r) for r in joined], dtype=float)

    n_pos = int(y.sum())
    head_cut = min(slice_size, n_labelled)
    head_cut_basis = (f"min(affordable slice {slice_size}, labelled head {n_labelled}); "
                      "on the live store every label sits above the incumbent floor, "
                      "so this cut can only ever equal the whole head")

    def arm(score: np.ndarray) -> dict:
        return {
            "n": n_labelled,
            "auc": _round_auc(auc_score(y, score)),
            "precision_at_cut": precision_at(joined, score, head_cut),
            "precision_at": [
                {"k": k, **precision_at(joined, score, k)}
                for k in sorted({n_pos, max(1, n_labelled // 4), head_cut})
                if 0 < k <= n_labelled
            ],
            "cut_basis": head_cut_basis,
        }

    arms = {"incumbent": arm(inc), "learned": arm(llr_learned)}
    arms["learned"]["auc_spread"] = _auc_spread(fit["fits"], y, lab_bands)
    # Monotone in the log-likelihood ratio at a fixed prior, so this must land on
    # the same number as `auc`: the calibration curve and the ranking are reading
    # one score, not two.
    arms["learned"]["prob_auc"] = _round_auc(auc_score(y, prob_learned))
    arms["learned"]["calibration"] = calibration_table(joined, prob_learned)
    ablation = arm(llr_dice)
    ablation.update({
        "replaced_feature": f"min(shared_neighbors, {NEIGHBOR_CAP}) * {NEIGHBOR_WEIGHT}",
        "replacement": "2 * shared_neighbors / (deg_a + deg_b)",
        "replacement_feature": DICE_FEATURE,
        "bands": DICE_EDGES,
        "auc_delta_vs_learned": (_delta(ablation["auc"], arms["learned"]["auc"])),
        "incumbent_shape": {
            "definition": "jaccard * 3.0 + (1.0 if shares_stem else 0.0) "
                          "+ (2*shared_neighbors/(deg_a+deg_b)) * 3.0",
            "weight_derivation": "the raw term min(shared,10)*0.3 caps at 3.0, so the "
                                 "normalised term is given that same 3.0 ceiling",
            **arm(inc_dice),
        },
    })
    arms["degree_ablation"] = ablation

    report["fit"] = {
        "algorithm": "fellegi_sunter_two_rate_em (naive independence, ordinal bands)",
        "library": "numpy only",
        "features": {k: v for k, v in FEATURE_EDGES.items()},
        "dice_bands": DICE_EDGES,
        "fit_pairs": len(unlabelled),
        "labelled_pairs_excluded_from_fit": True,
        "n_inits": n_inits,
        "init_priors": fit["priors"],
        "init_seeds": fit["seeds"],
        "logliks": [round(x, 3) for x in fit["logliks"]],
        "selected_init": fit["best_init"],
        "selected_prior": round(fit["best"]["prior"], 6),
        "em_iterations": fit["best"]["iterations"],
        "m_rates": fit["best"]["m"],
        "u_rates": fit["best"]["u"],
        "dice_fit": {
            "selected_prior": round(fit_dice["best"]["prior"], 6),
            "auc_spread": _auc_spread(fit_dice["fits"], y, lab_bands_dice),
        },
    }
    report["arms"] = arms

    inc_auc, learned_auc = arms["incumbent"]["auc"], arms["learned"]["auc"]
    report["comparison"] = {
        "auc_delta_learned_minus_incumbent": _delta(learned_auc, inc_auc),
        "auc_spread_reported_instead_of_single_fit": True,
        "affordable_slice": slice_size,
        "slice_larger_than_labelled_head": slice_size >= n_labelled,
    }
    report["scored_pairs"] = [
        {
            "a": r["a"], "b": r["b"], "verdict": r["verdict"],
            "incumbent": round(float(inc[i]), 6),
            "learned_llr": round(float(llr_learned[i]), 6),
            "learned_prob": round(float(prob_learned[i]), 6),
            "dice_llr": round(float(llr_dice[i]), 6),
        }
        for i, r in enumerate(joined[:MAX_SCORED_PAIRS])
    ]
    report["scored_pairs_total"] = n_labelled
    report["scored_pairs_shown"] = min(n_labelled, MAX_SCORED_PAIRS)

    report["caveats"] = [
        "every label is the incumbent LLM judge's own verdict on a pair the "
        "incumbent score selected, so both arms are scored against the "
        "predecessor's blind spots (Murray 2016, and the item's step-1 note)",
        "zero labels exist below the incumbent floor: the tail carries no ground "
        "truth, so recall over the pool is unmeasurable and only re-ranking "
        f"inside the {n_labelled}-pair labelled head is",
        f"{n_pos} positives against {n_labelled - n_pos} negatives on this "
        "holdout, so every Wilson interval here is wide by construction; the "
        "live join measured 2026-12-03 was 162 positives against 1,285 negatives",
        "EM maximises likelihood over the pool, not AUC over the labels; the "
        "spread across inits is the size of the local optimum, not a confidence "
        "interval",
        "no destructive auto-apply is implied: #990 confines automatic applies "
        "to CASE and PUNCT, a SUFFIX apply stays a human action, and this "
        "report changes only what reaches a human and in what order",
    ]
    return report


def default_report_paths(out_dir: Path, now: datetime | None = None) -> dict:
    """The one name this eval writes, under `out_dir`.

    It used to return a `dated` entry as well, and that copy is what #4876 clause 4
    removes. A dated `merge-matcher-eval-<date>.json` was the worst of both: no
    pattern in the retention sweep's `MEMORY_GRAPH_DATED_GLOBS` matches this stem,
    so the family was genuinely UNAGED (it accumulated and nothing deleted it),
    while the name LOOKED ageable enough that a test fnmatched it against a
    hand-written `semantic-*-????-??-??.jsonl` pattern and passed green. The fix is
    to stop emitting the name, not to widen that tuple — `MEMORY_GRAPH_DATED_GLOBS`
    is pinned to exactly the three `semantic-*` families by
    `tests/test_retention_sweep.py`, on the 2026-11-27 ruling that this store's
    reach covers nothing else.

    What the report's own date is for stays inside it: `generated_at_utc` and
    `inputs.candidate_log` name the week that produced the numbers. `now` remains a
    parameter and stays unused, so no caller has to learn which fields stopped
    needing a clock.
    """
    return {"latest": Path(out_dir) / f"{REPORT_STEM}-latest.json"}


def write_report(report: dict, out_dir: Path, now: datetime | None = None) -> dict:
    paths = default_report_paths(Path(out_dir), now)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, indent=2, sort_keys=False, ensure_ascii=False)
    for key in ("latest",):
        Path(paths[key]).write_text(text + "\n", encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pool-dir", default=str(POOL_DIR),
                    help="directory holding semantic-entity-candidates-<date>.jsonl")
    ap.add_argument("--candidate-log", default=None,
                    help="use this dated log instead of the newest one in --pool-dir")
    ap.add_argument("--verdict-cache", default=None,
                    help="defaults to <pool-dir>/semantic-verdicts-pairs.jsonl")
    ap.add_argument("--out-dir", default=str(POOL_DIR),
                    help="where the report goes; defaults to the memory-graph store")
    ap.add_argument("--slice", type=int, default=DEFAULT_SLICE,
                    help="the pair count a weekly run can afford to judge")
    ap.add_argument("--n-inits", type=int, default=4)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--check-baseline", action="store_true",
                    help=f"exit non-zero if any arm AUC moves more than "
                         f"{BASELINE_AUC_TOL} from the pinned 2026-12-03 run; the "
                         f"report is still written, because a run that fails a bar "
                         f"must leave its own numbers behind")
    args = ap.parse_args(argv)

    report = build_report(pool_dir=Path(args.pool_dir),
                          verdict_cache=Path(args.verdict_cache) if args.verdict_cache else None,
                          candidate_log=Path(args.candidate_log) if args.candidate_log else None,
                          slice_size=args.slice, n_inits=args.n_inits)
    paths = default_report_paths(Path(args.out_dir))
    report["inputs"]["report_written_to"] = {k: str(v) for k, v in paths.items()}
    written = write_report(report, Path(args.out_dir))
    arms = report.get("arms", {})
    if not args.quiet:
        labels = report.get("labels", {})
        print(json.dumps({
            "report": written,
            "labels": {k: labels.get(k) for k in ("joined", "joined_total", "unjoined")},
            "auc_incumbent": arms.get("incumbent", {}).get("auc"),
            "auc_learned": arms.get("learned", {}).get("auc"),
            "auc_spread": arms.get("learned", {}).get("auc_spread", {}).get("max_minus_min"),
            "auc_degree_ablation": arms.get("degree_ablation", {}).get("auc"),
        }, indent=2))
    if args.check_baseline:
        got = {k: arms.get(k, {}).get("auc") for k in BASELINE_AUC}
        drift = auc_drift(got)
        # Printed even under --quiet: an exit code alone does not say WHICH arm
        # moved, and this flag exists to be re-run by a future session that was not
        # here for the run.
        print(json.dumps({"arms": got, "baseline_auc": BASELINE_AUC,
                          "baseline_tol": BASELINE_AUC_TOL,
                          "baseline_drift": drift}, sort_keys=True))
        if drift:
            print(f"[FAIL] {len(drift)} arm(s) moved more than {BASELINE_AUC_TOL} from "
                  f"the pinned baseline: {sorted(drift)}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
