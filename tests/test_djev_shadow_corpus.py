"""The calibration corpus: a rotation must not be able to lower a floor's count (#5330).

`_enforce_cap` (#4410) renames `shadow.jsonl` aside at the byte cap and refills it with
one newest row per seam, so the traffic log is a WINDOW. `architecture/djev.md` §7.3
froze the `rerank` floor's basis at 84 `label_mass` answers and §6.2's dedupe corpus at
897 rows, both counted off that log, and the 2026-11-20 rotation left 9 of the 84 in the
rotated-out file and one in the new one. Measured 2026-12-20 against the live store: the
same command, `eval/djev/replay.py --floors`, prints `rerank` n=48 on
`shadow.jsonl` and n=84 with min 0.7546 / p05 0.8548 on `shadow.jsonl.bak-20261120`, and
nothing in the payload says which window it read.

So the rotated-out rows are folded into `shadow.corpus.jsonl`, which no prune reaches,
and `--floors` counts there. These nodes pin the writer half; the reader half is in
`tests/test_djev_replay.py` and §7.3's wording in `tests/test_djev_doc_claims.py`.

The pins, in the order they would fail:

* `test_a_cap_rotation_folds_the_rows_it_rotated_out_into_the_corpus` — the fold happens
  on the rotation path, verbatim, under a name the prune's glob cannot match;
* `test_the_prune_keeps_two_backups_and_still_leaves_the_corpus_intact` — clause 1's
  other half: the third rotation deletes its predecessor and the pruned file's rows are
  already in the corpus;
* `test_the_corpus_count_never_goes_down_across_two_rotations` — clause 2, including a
  seam that records nothing between the rotations;
* `test_the_seed_folds_the_existing_backups_without_touching_them` — clause 3: salvage
  reads the `.bak-` files and re-running it adds nothing;
* `test_a_fold_that_cannot_write_the_corpus_does_not_cost_the_rotation` — the corpus is
  never worth a dark seam.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import pytest

from app import djev, djev_shadow

#: 20 bytes — the cap is configured in MB, so "over the cap" means a cap smaller than a
#: row, not a file large enough to fill a disk. Same trick as `tests/test_djev_shadow.py`.
_TINY_MB = 20 / (1024 * 1024)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """Never the live store, and never the live CORPUS.

    `_rotate` now writes two files, so patching `SHADOW_LOG` alone — which is all
    `tests/test_djev_shadow.py` needed before this change — would fold a rotation's
    fixture rows into `~/.local/state/lloyd-djev/shadow.corpus.jsonl`, the very file the
    floors are calibrated from. That is #1324's defect with one more path.
    """
    monkeypatch.setattr(djev_shadow, "STATE_DIR", tmp_path)
    monkeypatch.setattr(djev_shadow, "SHADOW_LOG", tmp_path / "shadow.jsonl")
    monkeypatch.setattr(djev_shadow, "SHADOW_CORPUS", tmp_path / "shadow.corpus.jsonl")
    monkeypatch.setattr(djev_shadow, "CORPUS_SOURCES",
                        tmp_path / "shadow.corpus.sources.tsv")
    monkeypatch.setattr(djev_shadow, "PENDING_DROPS", tmp_path / "drops.json")
    monkeypatch.setenv("LLOYD_DJEV_SHADOW", "1")
    monkeypatch.setattr(djev, "enabled", lambda: True)
    djev_shadow.reset_for_tests()
    yield
    djev_shadow.reset_for_tests()


def _row(ts: float, seam: str, *, label_mass: float | None = None,
         **extra) -> str:
    """One shadow row exactly as the recorder would write it, as one raw line."""
    row: dict = {"ts": ts, "seam": seam, "n_questions": 1}
    if label_mass is not None:
        row["djev"] = {"answers": {"q0": {"label_mass": label_mass, "argmax": "0"}}}
    row.update(extra)
    return json.dumps(row)


def _seed(tmp_path, *raw_lines, name: str = "shadow.jsonl") -> None:
    (tmp_path / name).write_text("".join(ln + "\n" for ln in raw_lines),
                                 encoding="utf-8")


def _read(path) -> list[str]:
    from pathlib import Path
    p = Path(path)
    return [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] \
        if p.exists() else []


def _cap(monkeypatch, mb):
    monkeypatch.setattr(djev_shadow, "config",
                        lambda: {**djev_shadow.DEFAULTS, "seams": {},
                                 "max_log_mb": mb})


def _backups(tmp_path):
    return sorted(tmp_path.glob(f"{djev_shadow.BACKUP_PREFIX}*"))


def _force_rotation(monkeypatch, ts: float, seam: str = "action_review") -> None:
    """One `_write` past the cap: the same entry point production uses."""
    _cap(monkeypatch, _TINY_MB)
    djev_shadow._write(json.loads(_row(ts, seam)))


# ---------------------------------------------------------------------------
# Clause 1: the rotation appends, and the prune cannot reach the corpus
# ---------------------------------------------------------------------------

def test_a_cap_rotation_folds_the_rows_it_rotated_out_into_the_corpus(monkeypatch,
                                                                     tmp_path):
    """The fold is on the rotation path, in the same store, verbatim.

    `MAX_BACKUPS = 2` means at most two rotations exist, so every consumer that counts a
    calibration corpus off the log reads a window that loses nearly all its rows at each
    cap hit — which is how §7.3's 84 became unreproducible. The corpus name is asserted
    against `BACKUP_PREFIX` rather than typed twice, because the ONE property that keeps
    it alive is that `_prune_backups`' glob cannot name it.

    The lines have to arrive byte-identical: the row IS the observation, and a fold that
    re-serialised it would rewrite the distribution the floors are measured on — the same
    reason `_rotate` carries rows verbatim. So the `é` escape and the key order below are
    the assertion, not decoration.
    """
    kept = _row(1_780_000_150.0, "dedupe", label_mass=0.91)
    unicode_row = ('{"seam": "rerank", "schema": "abc\\u00e9f", "ts": 1780000100.0, '
                   '"djev": {"answers": {"q0": {"label_mass": 0.7546}}}}')
    stale = _row(1_780_000_000.0, "entity")
    _seed(tmp_path, stale, unicode_row, kept)

    _force_rotation(monkeypatch, 1_780_000_200.0)

    corpus = tmp_path / djev_shadow.CORPUS_NAME
    assert corpus.is_file(), (
        f"no corpus was written at {corpus} while a rotation moved 3 rows out of the log")
    folded = _read(corpus)
    assert kept in folded and unicode_row in folded and stale in folded, (
        "the rotated-out rows are not in the corpus verbatim: key order, the `\\u00e9` "
        "escape and the field set all have to survive the fold, because a folded row is "
        "the sample a floor is measured on")
    assert corpus.name.startswith("shadow.corpus") and not corpus.name.startswith(
        djev_shadow.BACKUP_PREFIX), (
        f"the corpus is named {corpus.name!r}, inside the backup prefix "
        f"{djev_shadow.BACKUP_PREFIX!r} that `_prune_backups` globs — two rotations from "
        "now the prune would delete the corpus with the backups")
    assert len(_backups(tmp_path)) == 1, (
        "the rotation produced no backup, so this node is not testing a rotation")
    assert djev_shadow.CORPUS_NAME not in [b.name for b in _backups(tmp_path)]

    # The corpus is beside the log, not a rename of it: the traffic window keeps the
    # newest-per-seam rows it always kept (#1372's liveness signal), oldest-first.
    assert _read(tmp_path / "shadow.jsonl") == [stale, unicode_row, kept,
                                                _row(1_780_000_200.0,
                                                     "action_review")], (
        "the rotation's own carry changed as well as the fold; the corpus is additive")
    stats = djev_shadow.corpus_stats()
    assert stats["seams"]["rerank"]["label_mass"] == 1, (
        "the corpus count is not counting `label_mass` answers, which is the only figure "
        "`--floors` reads")


def test_the_prune_keeps_two_backups_and_still_leaves_the_corpus_intact(monkeypatch,
                                                                       tmp_path):
    """Clause 1's second half, and the reason the fold runs BEFORE the prune.

    Two `.bak-` files already exist when the third rotation lands, so `_prune_backups`
    deletes the oldest — and the rows in the file being rotated out at that moment must
    already be in the corpus, or the deletion is the loss this item is about. The
    unique-bytes row below is the witness: after the prune it exists in exactly one
    place, the corpus.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    old = tmp_path / f"{djev_shadow.BACKUP_PREFIX}{stamp}-oldest"
    mid = tmp_path / f"{djev_shadow.BACKUP_PREFIX}{stamp}-mid"
    unique = _row(1_779_000_000.0, "rerank", label_mass=0.7546)
    old.write_text(_row(1_778_000_000.0, "dedupe") + "\n", encoding="utf-8")
    mid.write_text(_row(1_778_100_000.0, "entity") + "\n", encoding="utf-8")
    stale = time.time() - 7_200
    os.utime(old, (stale, stale))
    os.utime(mid, (stale + 60, stale + 60))
    _seed(tmp_path, unique)

    _force_rotation(monkeypatch, 1_780_000_300.0)

    survivors = [b.name for b in _backups(tmp_path)]
    assert len(survivors) == djev_shadow.MAX_BACKUPS, (
        f"`MAX_BACKUPS` is {djev_shadow.MAX_BACKUPS} but {len(survivors)} backups "
        f"survived: {survivors}")
    assert old.name not in survivors, (
        "the prune did not run, so nothing here tested the corpus surviving a deletion")
    corpus = tmp_path / djev_shadow.CORPUS_NAME
    assert corpus.is_file() and unique in _read(corpus), (
        f"the rows of the file this rotation moved aside are not in the corpus while its "
        f"predecessor was just deleted from {tmp_path}: the fold has to precede the prune")
    assert djev_shadow.CORPUS_NAME not in survivors
    assert tmp_path / djev_shadow.CORPUS_SOURCES_NAME in list(tmp_path.iterdir()), (
        "nothing journals which files were folded, so the seed could not tell a fresh "
        "store from a seeded one")


# ---------------------------------------------------------------------------
# Clause 2: monotone across rotations
# ---------------------------------------------------------------------------

def test_the_corpus_count_never_goes_down_across_two_rotations(monkeypatch, tmp_path):
    """Two rotations in sequence leave every seam's corpus count no lower than before the
    first, INCLUDING a seam that recorded nothing between them.

    The dark seam is the case that matters: `_newest_row_per_seam` carries its one row
    forward, so at the next rotation that same row is rotated out again and folded a
    second time. The corpus is append-only, so the file only grows; the count the floors
    are read off is of DISTINCT rows (`read_unique_rows`), so a re-folded row is one
    observation and not two. A count that went down at a rotation is the defect; a count
    that double-counts a carried row is the neighbouring one, and both are asserted here.
    """
    now = 1_780_000_100.0
    rerank_row = _row(now - 300_000, "rerank", label_mass=0.8548)
    _seed(tmp_path, rerank_row,
          _row(now - 200_000, "dedupe", label_mass=0.62),
          _row(now - 100_000, "dedupe", label_mass=0.71))

    _force_rotation(monkeypatch, now)
    first = djev_shadow.corpus_stats()["seams"]
    assert first["rerank"]["rows"] == 1 and first["dedupe"]["rows"] == 2, first

    # A seam that records nothing: only `action_review` traffic between the rotations.
    _cap(monkeypatch, djev_shadow.DEFAULTS["max_log_mb"])
    for k in range(3):
        djev_shadow._write(json.loads(_row(now + 10 + k, "action_review")))
    _force_rotation(monkeypatch, now + 100)

    second = djev_shadow.corpus_stats()["seams"]
    for seam, before in first.items():
        assert second[seam]["rows"] >= before["rows"], (
            f"the {seam} corpus count fell from {before['rows']} to "
            f"{second[seam]['rows']} across a rotation — a floor calibrated against "
            f"{before['rows']} answers would then be read off fewer, which is #5330")
    assert second["rerank"]["rows"] == 1, (
        "a `rerank` row carried into the new log and rotated out again was counted twice; "
        "the corpus is append-only but a floor's `n` has to be distinct observations")
    assert second["rerank"]["label_mass"] == 1, second
    assert second["action_review"]["rows"] == 4, second   # 3 written between + 1 by the
    # rotation that cut the store itself
    assert djev_shadow.corpus_stats()["duplicate_rows"] >= 1, (
        "no duplicate row was ever folded, which means the carry-under-rotation this "
        "node is about did not happen and the monotonicity assert above proved nothing")


# ---------------------------------------------------------------------------
# Clause 3: the seed route
# ---------------------------------------------------------------------------

def test_the_seed_folds_the_existing_backups_without_touching_them(tmp_path,
                                                                  monkeypatch):
    """Salvage, pinned: read the `.bak-` files, fold them, leave them standing.

    The live store's situation, measured 2026-12-20: §7.3's 84 answers and §6.2's 897
    dedupe rows survive only inside `shadow.jsonl.bak-20260927` and
    `shadow.jsonl.bak-20261120`, and `_prune_backups` deletes the first at the next cap
    hit (~2026-12-31 at the measured 6.55 MB/day) and the second at the one after
    (~2027-02-10). So the seed must not rename, rewrite or delete the thing it is
    salvaging — a fold that consumed the backups would make the salvage and the loss the
    same operation — and it must be safe to run twice, because the operator who runs it
    against the live store will not remember whether they already did.
    """
    shared = _row(1_779_500_000.0, "rerank", label_mass=0.7546)
    older = tmp_path / f"{djev_shadow.BACKUP_PREFIX}20260927"
    newer = tmp_path / f"{djev_shadow.BACKUP_PREFIX}20261120"
    older.write_text("\n".join([_row(1_778_000_000.0, "dedupe", label_mass=0.58),
                                shared]) + "\n", encoding="utf-8")
    newer.write_text("\n".join([shared,
                                _row(1_779_900_000.0, "dedupe", label_mass=0.83),
                                "not json at all"]) + "\n", encoding="utf-8")
    _seed(tmp_path, _row(1_780_000_000.0, "entity"))          # the live window
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (older, newer)}
    live_before = _read(tmp_path / "shadow.jsonl")

    report = djev_shadow.seed_corpus(store=tmp_path)

    assert report["found"] == 2 and len(report["folded"]) == 2, report
    stats = djev_shadow.corpus_stats()
    assert stats["seams"]["rerank"]["rows"] == 1 and \
        stats["seams"]["rerank"]["label_mass"] == 1, (
        f"the row both backups carry was counted {stats['seams']['rerank']} times: the "
        "seed folds overlapping windows and the count has to be of distinct rows")
    assert stats["seams"]["dedupe"]["rows"] == 2, stats
    assert stats["rows"] == 3, (
        f"the corpus holds {stats['rows']} distinct rows from two 2-row and 3-row "
        "backups sharing one row; a torn line is dropped and a shared row is one row")
    for name, (raw, mtime) in before.items():
        p = tmp_path / name
        assert p.is_file(), f"the seed deleted the file it was salvaging from: {name}"
        assert p.read_bytes() == raw, f"the seed rewrote {name}"
        assert p.stat().st_mtime_ns == mtime, (
            f"the seed touched {name}'s mtime; `st_mtime` is what `_prune_backups` "
            "orders by, so touching it rearranges which history gets deleted")
    assert _read(tmp_path / "shadow.jsonl") == live_before, (
        "the seed touched the live log; it folds rotated windows only")

    corpus = tmp_path / djev_shadow.CORPUS_NAME
    corpus_bytes = corpus.read_bytes()

    again = djev_shadow.seed_corpus(store=tmp_path)
    corpus_bytes_after = corpus.read_bytes()
    assert again["found"] == 2 and again["folded"] == [], (
        f"a second seed re-folded {again['folded']}, so the route that has to be safe to "
        "re-run is not")
    assert again["skipped"] and all(
        s["reason"] == "already-folded" for s in again["skipped"]), again
    assert djev_shadow.corpus_stats()["rows"] == 3, (
        "the second seed added rows: the count a floor is calibrated against moved "
        "because somebody typed the command twice")
    assert corpus_bytes_after == corpus_bytes, (
        "the second seed rewrote the corpus file instead of leaving it alone; append-only "
        "means the bytes already folded never change")


def test_a_seed_on_a_store_with_nothing_to_fold_reports_zero(tmp_path):
    """A fresh store is not an error, and an empty corpus is not a seeded one.

    The owed route runs the seed against the live store and records the per-seam `n`; a
    `0` has to mean "this store has never rotated" rather than "the fold failed", or the
    reading is undatable — which is the failure this item is about.
    """
    report = djev_shadow.seed_corpus(store=tmp_path)
    assert report["found"] == 0 and report["rows"] == 0, report
    stats = djev_shadow.corpus_stats()
    assert stats["exists"] is False and stats["rows"] == 0, stats


# ---------------------------------------------------------------------------
# The fold must never cost a rotation
# ---------------------------------------------------------------------------

def test_a_fold_that_cannot_write_the_corpus_does_not_cost_the_rotation(monkeypatch,
                                                                       tmp_path):
    """The corpus is never worth a dark seam.

    `seam_log_stats` marks a seam `dark` at `rows == 0`, so a rotation that raised before
    writing the carried rows would report EVERY seam dark at once — #1372's alarm fired by
    the salvage mechanism. A directory standing where the corpus belongs makes the fold's
    own `open("a")` raise, and the rotation still has to carry its rows and prune.
    """
    corpus = tmp_path / djev_shadow.CORPUS_NAME
    corpus.mkdir()
    stale_dedupe = _row(1_780_000_000.0, "dedupe")
    newest = _row(1_780_000_100.0, "rerank", label_mass=0.9)
    _seed(tmp_path, stale_dedupe, newest)

    _force_rotation(monkeypatch, 1_780_000_200.0)

    assert _read(tmp_path / "shadow.jsonl") == [stale_dedupe, newest,
                                                _row(1_780_000_200.0,
                                                     "action_review")], (
        "a fold that could not write took the rotation's carried rows with it, so every "
        "seam reads dark and the #1372 alarm fires on the salvage path")
    assert len(_backups(tmp_path)) == 1, (
        "the fold's failure skipped the prune; the corpus is additive and must not be "
        "able to stop the bound #4410 landed")
