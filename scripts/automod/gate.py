"""The promotion gate: sixteen rungs, cheapest first, every one fails closed.

"Fails closed" is not a slogan here — it is the reason `_rung` catches every
exception and records it as a FAILED rung. With no human review tier, a rung
that errors and is read as "didn't fail" would silently remove a check.

The gate always runs **from the live tree** against the worktree, so a
candidate that weakens the gate is judged by the old gate, not by itself.

Rung order is a cost ladder, and it short-circuits: an import error should
cost 3 seconds, not a full canary boot. The number in front of each name is its
index in the order `Gate.run` builds, which is the ONE numbering this tree has:
it is the same ordinal a round's `rungs[]` records carry, the two conditional
rungs hold their positions in it rather than sitting outside it, and
`tests/test_automod_doc_claims.py` fails a rung that was inserted into the ladder
without the prose being renumbered.

  0 preflight      ~1s    lock, clean tree, ancestry, diff scope; with an item
                          bound, that it has clauses and the diff has a test
  1 vet            ~1s    OBSERVE-ONLY structural pass over the change set
                          itself (scripts/automod/vet.py): a file non-empty at
                          base and empty at HEAD, a newly-added binary blob
                          outside the binary allowlist, a diff over the changed-
                          line ceiling. Records into report + ledger; blocks
                          nothing until a soak of real landings says it may.
  2 code_rules     ~2s    OBSERVE-ONLY code-shape rules over the round's changed
                          .py files (scripts/automod/code_rules.py + its .toml):
                          every rule cites the incident or doc claim it encodes,
                          an uncited rule is a load error, and the matcher is
                          stdlib `ast` — one module's tree at a time, so no
                          cross-file flow and no taint. Records into report +
                          ledger; blocks nothing, and no round in #2574 flips one.
  3 recovery       ~1s    OBSERVE-ONLY recoverability of the state OUTSIDE the
                          diff (scripts/automod/recovery.py): the round's changed
                          paths are mapped through a checked-in table to the
                          non-git state that APPLYING the change mutates —
                          supervisor's loaded program set, the user manager's unit
                          set, the guardian's pinned snapshot, the KG store, the
                          job queue, the running config — and a read-only witness
                          is captured per surface. Recovery is credited only when
                          every captured field comes back byte-equal; a surface
                          that cannot be read, or that has no inverse, is
                          `unevaluated` / `unrecoverable`, never clean. Records
                          into report + ledger; blocks nothing, and no candidate is
                          applied-and-unwound yet (#3930 step 3 deferred).
  4 static         ~8s    compileall, import smoke, pyflakes delta
  5 pyright       ~1-30s  OBSERVE-ONLY type-check delta (scripts/automod/
                          typecheck.py): pyright over the round's changed .py
                          files plus the inbound callers of its changed
                          module-level symbols — the same run at HEAD and at the
                          round's base, reported as the multiset difference
                          (rule+symbol+file, never line), fork excluded. It sees
                          the caller a signature break breaks that the diff never
                          touched, which is what pyflakes cannot and #528
                          explicitly does not do. Recorded; blocks nothing until
                          a soak of real rounds says it may.
  6 prose_consumers ~2-20s OBSERVE-ONLY durable consumers of the names this round
                          retires (scripts/automod/prose_consumers.py): the
                          module-level symbols the diff deletes plus the paths and
                          roots its removed literals name, grepped over the vault —
                          `skills/**/SKILL.md` and `autonomy/<id>-<slug>.md` as the
                          instruction corpus, `backlog`/`knowledge`/`memory`/`lloyd`
                          as the record corpus, counted and not listed. Root-anchored
                          so a retired path is never found in the tail of a live one.
                          Records into report + ledger; blocks nothing, and is the
                          only rung that looks outside the code tree at all.
  7 frontend       ~5s    CONDITIONAL rung: the tsc delta and a vite
                          build over the round's `web/` paths, recorded
                          as SKIPPED when no `web/` path changed.
  8 tests         full pytest on `automod.gate.test_workers` xdist workers;
                          the 2026-12-22 ledger replay measured median tests
                          rung time 2463.5 s over the last 20 full gates.
                          A collected-count floor follows.
                          A failure under load is re-run serially before it
                          is believed; a real one re-probes the failing files
                          at the round's base to say whose breakage it is, and
                          a failure that is not the round's (pre-existing or
                          flaky, in a file the diff did not touch) PASSES the
                          rung, recorded and filed as a `red-tree` item
  9 prompt_surface cond.  CONDITIONAL rung: the scored behavioural
                          check on what the model is told, run only for
                          a prompt-surface diff.
 10 review      60-180s   a second reader: a fresh session on the LIVE
                          backend grades the diff against the item's
                          acceptance clauses (scripts/automod/review.py).
                          Refuses with findings; the premise verdict decides
                          whether the item is retried or handed to a human.
                          Skipped (recorded) only when no item is bound.
 11 venv        0-300s    only when requirements changed (reflink + uv)
 12 judgment_replay cond. CONDITIONAL rung: only when a judging prompt's TEXT changed (judgment_replay.py)
 13 canary_boot  ~30s    both /health green, tool floor, config-follows-code
 14 canary_smoke ~30s    one real turn, sentinel through a real Bash call (recorded as
                          SKIPPED when the engine is unreachable; `skip_smoke` is refused while it answers)
 15 drill        ~90s    only when the diff touches the rollback path

`frontend` (7) and `prompt_surface` (9) are numbered where they run rather than
listed beside the ladder, because a rung that is unnumbered is a rung a citation
cannot point at. `vet`, `code_rules`, `recovery`, `pyright` and `prose_consumers` are the five
rungs that read the change set itself rather than the behaviour it produces (only
`recovery` also reads the live state the diff reaches, because that is the
thing it is measuring), and the five deliberately written not to block: each records into the round event and waits
for a soak of real landings before any of them is allowed to refuse one. A type
checker is in this ladder because the analyser is cheap, deterministic and cannot be
argued with, which is exactly what a loop with no human review tier needs; it is
observe-only because nobody has yet measured how often it is right.

`review` sits after `tests` so the grader can trust a green tree and is
handed the counts, and before `venv` so a refusal saves the venv build, the
boot, the smoke and the drill — and because `canary_smoke` must immediately
precede `drill` (the drill needs the canary's ports).
"""

from __future__ import annotations

import json
import re
import shutil
import statistics
from collections import Counter
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from app import lint_findings
from scripts.automod import canary as C
from scripts.automod import canary_smoke as CS
from scripts.automod import chrome_dist as _cd
from scripts.automod import code_rules as CR
from scripts.automod import frontend_layout as _fe_layout
from scripts.automod import frontend_probe as _fe_probe
from scripts.automod import layout_fixture as _layout_fixture
from scripts.automod import predating as PR
from scripts.automod import prose_consumers as PC
from scripts.automod import recovery as REC
from scripts.automod import item_class as IC, spec, state as S, testpaths as TP, typecheck as TC, \
    vet as V, worktree as W

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent
PYTEST_MIN_COLLECTED = 1000
# Collected is not the same as run. `pytest -q` exits 0 having collected 1632
# items and executed none of them if a conftest import fails into a
# module-level skip, or if a round adds a broad `skipif`. Both counts have to
# hold, or the rung's own guarantee ("the suite still passes") is satisfied by
# a suite that did nothing.
PYTEST_MIN_PASSED = 1000
# Neither 1000 above is the figure the `tests` rung applies any more (#3250); both
# are the FLOOR of a figure derived per run by `_pytest_floors`, the treatment #3143
# gave the skip rail below. They were budgeted against a ~9,600-test suite —
# `architecture/testing.md`'s 2026-09-24 review log records `collected` 9,583-9,620,
# so 1000 was a tenth of it — while the green full rungs of 2026-10-24 report
# `collected` 21,298-21,348, which makes the bare literal under 5% of the suite it
# bounds. And `collected` here is the run's own run-plus-skipped total, not pytest's
# collection report (`_PYTEST_COUNT_WORDS`), so it cannot tell a full run from a
# twentieth of one: a run that executed 1,200 of ~21,300 nodes and failed nothing
# cleared both floors until the figure moved with the suite.
PYTEST_FLOOR_FRACTION = 0.25
# The ONE fraction both pytest floors are derived by, named rather than spelled
# twice — two literals tuned apart is the lottery #2205 named. A quarter of the
# recent green full median, which on the ledger of 2026-10-24 (bases 21,341 collected /
# 21,300 passed) yields floors of 5,335 and 5,325: 5.3x the literals, and a tenth of the
# suite refused outright.
#
# What bounds this number is the vacuity probe, and the bound is conditional in a way
# that has to be stated exactly. `scripts/maintenance/guard_vacuity.py` drives the real
# `Gate.rung_tests` over ABSOLUTE suite shapes — `HEALTHY = suite(6289, 6274, 13, 2)`
# and `skipped_1600 = suite(6000, 4300, 1600, 100)` — and its driver scrubs
# `gate_mod.S.ROUNDS_DIR`, so the figure it measures is the literal and the fraction
# cannot move the probe at all. That scrub is load-bearing, and measured: without it the
# probe reads the live store, the guard is measured at 5,325 against a mutant holding
# 1,000, `PYTEST_MIN_PASSED class=collected_not_run` and `PYTEST_MAX_SKIPPED
# class=skipped_1600` both go guard=BLOCK mutant=BLOCK, and the reported rate moves
# 3/13 -> 5/13 on an unchanged commit. If it is ever removed the ceiling becomes the
# tighter of two figures computed against today's bases — 6289 / 21337 = 0.294 (the
# healthy fixture must still PASS) and 4300 / 21300 = 0.20 (skipped_1600 must fail on
# the skip rail, not on the passed floor) — which is BELOW 0.25. So the fraction is
# pinned by a test, not by this comment:
# `tests/test_gate_tests_floors.py::test_the_probe_measures_its_rung_fixtures_with_no_rounds_store_behind_them`
# asserts the scrub exists and re-derives both bounds. What bounds 0.25 unconditionally
# is the real suite: a green full run reports ~21,300 passed against a 5,325 floor, 4x
# margin, and a truncated run at a tenth of the suite is refused.
# The FLOOR of the tests rung's skip ceiling, not the ceiling it applies (#3143).
# What the rung now refuses is `max(this, base_skips + PYTEST_SKIP_HEADROOM)`,
# computed per run by `_skip_ceiling`, because the absolute figure had stopped
# describing the suite: the ledger read 39 skips against this 40 on 2026-10-22,
# a margin of one, and it had already moved 32/33 -> 38 -> 39 with no round at
# fault — the counted set is a property of the tree (the dashboard pins skip
# whenever a worktree has no vite), so a fixed rail refuses rounds for a fact
# nobody changed. Refusing on that is the #2637 failure all over again, and every
# past near-miss was answered by a bigger literal, which is the lottery #2205
# named. Raising the FIGURE is on no open item: #2205 and #2214 asked for a bigger
# one and closed as unnecessary when #2233's fix took the wall they named away, and
# #3143 derived the margin without moving this figure. The 55 stays unreferenced by
# `main`, on `automod/SM_20261005_024736` (`dbfddc60`), if the count ever climbs.
#
# The name and the exact spelling of this assignment are load-bearing for two
# readers that match on text rather than on behaviour: the nodes in
# tests/test_gate_parallel_tests.py and tests/test_skip_inventory.py that grep
# this file for `PYTEST_MAX_SKIPPED = 40`, and the vacuity guard's
# site_needle/symbol in scripts/maintenance/guard_vacuity.py — whose 10**12
# mutant only diverges because `_skip_ceiling` reads THIS global at call time, so
# a derived ceiling built on a copy of the number would silently blind the guard.
PYTEST_MAX_SKIPPED = 40
#: How far above the measured baseline the ceiling may sit (#3143, resized by
#: #3605). The figure here — 14 — is one lost dependency's measured skip width plus
#: one, where the width is the whole cost of the dependency and not the size of the
#: pin file: on 2026-10-31 round `SM_20261031_000301` lost `web/node_modules` and
#: chromium together, printed `10 of 10 pins in test_dashboard_responsive.py`
#: naming both reasons, and came in 13 skips over a base of 37 — only ten of
#: those thirteen are that file, because the same two absent dependencies take
#: dependent nodes elsewhere with them. Sized against the ten-node pin block
#: alone the rail sat under the loss it documents, so the round was refused and
#: the refusal blamed the diff for the box. A round that ADDS fifteen skips is
#: still refused. It is headroom, not a licence: the rail is a WIDTH and is
#: never widened by a finding — `pin_findings` is printed, never consulted here
#: — so the room below covers a dependency's width whether or not the suite
#: attributed it, and the base is a median, so three of the five newest green
#: rounds must actually take the room before the rail moves.
PYTEST_SKIP_HEADROOM = 14
#: How many green full runs the base is the median of, and how many round
#: directories the probe may read at all. Five because a median of five cannot be
#: dragged by one odd round and cannot be dragged down by one partial run (those
#: rows are excluded outright — a partial rung reports `tests_skipped: 0` for the
#: whole suite, which would pull the base under the floor). The scan cap exists
#: because the rounds store held 1994 directories on 2026-10-22 and this runs on
#: the gate's hot path: sixty newest directories holding fewer than five green
#: full `tests` rungs is a ledger that has stopped saying anything, and then the
#: floor is the right answer.
PYTEST_SKIP_BASE_SAMPLES = 5
PYTEST_SKIP_BASE_SCAN_CAP = 60
UV_BIN = Path.home() / ".local" / "bin" / "uv"


# The cap on a rung's STORED detail (#2726). Named because the cap is the thing
# a `tests` verdict has to fit inside: it is applied here in the runner, one
# level above the rung function, so a rung can write a legible verdict and the
# round can still read a truncated one.
DETAIL_MAX_CHARS = 2000
# What a cut is allowed to end with. A bare `[:2000]` ended mid-identifier in
# round SM_20261014_233144 (`...test_the_words_knob_escalates_and_n`), and a
# clipped node id reads as the name of a test that does not exist — the exact
# shape that made round SM_20260913_165927 invent a test file and file blocker
# #1093 against the gate for it.
DETAIL_CLIP_NOTE = " …[rung detail clipped here — the blame is above, full node lists in its data]"
# What a `tests` verdict says when it gave up part of the pytest tail to keep its
# own blame inside that budget (#2726). The tail is the expendable half: output a
# reader can reproduce from the run, against node ids the sentence is the only
# place they are named in order.
VERDICT_TAIL_NOTE = " …[pytest tail shortened so the blame above stays whole]"


def _clip_detail(text: str, limit: int = DETAIL_MAX_CHARS) -> str:
    """Cut a rung detail to `limit`, saying so at the cut rather than ending on
    half a node id."""
    if len(text) <= limit:
        return text
    return text[:max(0, limit - len(DETAIL_CLIP_NOTE))].rstrip() + DETAIL_CLIP_NOTE


@dataclass
class RungResult:
    name: str
    ok: bool
    detail: str = ""
    seconds: float = 0.0
    data: dict = field(default_factory=dict)


@dataclass
class GateReport:
    round_id: str
    base: str
    head: str
    changed_paths: list[str] = field(default_factory=list)
    rungs: list[RungResult] = field(default_factory=list)
    ok: bool = False
    venv: str | None = None
    #: #4074 — what a pre-flight firing-rate replay said about a check this round proposes,
    #: or the literal `"absent"` when the round ran none. A field, never a rung: it changes
    #: no verdict by design, until the ~10-qualifying-round refusal bar is ruled on.
    pre_replay: "dict | str" = "absent"

    def to_dict(self) -> dict:
        return {
            "round_id": self.round_id, "base": self.base, "head": self.head,
            "ok": self.ok, "changed_paths": self.changed_paths, "venv": self.venv,
            "pre_replay": self.pre_replay,
            "rungs": [{"name": r.name, "ok": r.ok, "detail": r.detail,
                       "seconds": round(r.seconds, 2), **({"data": r.data} if r.data else {})}
                      for r in self.rungs],
        }


#: #4074 — the file a pre-flight firing-rate replay writes inside a round's directory:
#:
#:     .venvs/lloyd/bin/python -m app.behaviour_exhibit --candidate SPEC.yaml \
#:         --planted-control TRACE.json --emit-report <ROUNDS_DIR>/<round_id>/pre_replay.json
#:
#: The round directory rather than the worktree because the worktree is what the scope
#: check enumerates: an untracked artifact in there is a diff line the round did not author,
#: and one in `~/.local/state/lloyd-automod/rounds/<id>/` is a round record, which is what
#: this is. Nothing writes it for you — a round that wants the block runs the replay.
PRE_REPLAY_FILE = "pre_replay.json"

#: The six things the round record owes a reader about a pre-flight: which predicate was
#: replayed, over which corpus, how much of it, how often it would have fired, whether it
#: can catch a violation when handed one, and whether the corpus could show the failure at
#: all. Anything longer lives in the emitted report, which sits beside `gate.json`.
PRE_REPLAY_FIELDS = ("predicate_path", "corpus_fingerprint", "units_scanned",
                     "firing_rate", "planted_control", "representability")


def pre_replay_block(round_id: str, *, rounds_dir: "Path | None" = None) -> "dict | str":
    """Read this round's pre-flight report, or say there was none. Never raises.

    A report this cannot parse is reported as `unreadable: …` rather than folded into
    `"absent"`, because those are different claims: one says nobody ran a pre-flight, the
    other says somebody ran one and the harness lost its evidence. The value is a
    projection, not the artifact — `gate.json` is copied at landing and then deleted with
    the worktree, so it carries the six figures and their status, and the full sample list
    stays in `pre_replay.json` beside it.

    Which shape was read is itself part of the answer, under `projection`: `cli` for what
    `behaviour_exhibit --candidate` writes, `manual` for a hand-replayed report whose figures
    live in `rows[]` (#4796: the hand replay of the #4634 credential guard published
    0/40850 beside a 1/1 control and projected as six nulls, because a mapping with no
    `candidate` key is neither `absent` — somebody did run it — nor `unreadable` — the file
    parsed), and `unknown` for a mapping that is neither, which now says so by name instead
    of returning the same silent nulls.

    It is read at report time and consulted by no rung, which is the whole of #4074 step 5:
    publish the rate beside the verdict for ten qualifying rounds before anyone is allowed
    to refuse on it.
    """
    path = (Path(rounds_dir) if rounds_dir is not None else S.ROUNDS_DIR) / round_id / PRE_REPLAY_FILE
    if not path.is_file():
        return "absent"
    try:
        rep = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rep, dict):
            raise ValueError(f"expected a mapping, got {type(rep).__name__}")
    except (OSError, ValueError) as exc:
        return f"unreadable: {type(exc).__name__}: {exc}"
    if not isinstance(rep.get("candidate"), dict):
        # A hand-replayed report, or one in a shape this reader has never seen: both are
        # projected by `alt_shape_preplay_block` at the foot of this module, where #4796's
        # code lives so that no line number above this one moves.
        return alt_shape_preplay_block(rep, path)
    cand = rep.get("candidate") or {}
    cor = rep.get("corpus") or {}
    ctl = rep.get("planted_control") or {}
    return {
        "predicate_path": cand.get("path"),
        "candidate_id": cand.get("id"),
        "in_git_index": cand.get("in_git_index"),
        "source": cand.get("source"),
        "corpus_fingerprint": cor.get("fingerprint"),
        "units_scanned": rep.get("units_scanned"),
        "matches": rep.get("matches"),
        "firing_rate": rep.get("firing_rate"),
        "status": rep.get("status"),
        "planted_control": {"ok": ctl.get("ok"), "status": ctl.get("status"),
                            "traces": ctl.get("traces") or []},
        "representability": cand.get("representability"),
        "tree": rep.get("tree"),
        "cache_hit": (rep.get("cache") or {}).get("hit"),
        "measured_at": rep.get("measured_at"),
        "report_path": str(path),
        "gated_on": None,
        "projection": PREPLAY_SHAPE_CLI,
    }


def _run(cmd: list[str], cwd: Path | None = None, env: dict | None = None,
         timeout: float = 900.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env,
                          capture_output=True, text=True, timeout=timeout, check=False)


#: A test file that executed none of its pinned assertions says so with this
#: prefix in its output (`tests/dashboard_pins.py`, #1691).
PIN_FINDING_PREFIX = "DASHBOARD_PINS_NOT_EXECUTED"

PIN_FINDING_RE = re.compile(rf"{re.escape(PIN_FINDING_PREFIX)}[^\n]*")

#: The environment variable that promises a run its frontend dependencies are
#: reachable: `tests/dashboard_pins.py` reads it and turns a pin that never
#: executed into a FAILURE rather than a skip. The helper keeps its OWN copy of the
#: spelling (`dp.DECLARED_ENV`) because it has to stay importable in a scratch tree
#: with no `scripts/` package, so what holds the two together is a test, not an
#: import — see `test_the_two_ends_of_the_seam_are_named_in_both_files`.
FRONTEND_PINS_ENV = "LLOYD_FRONTEND_PINS_AVAILABLE"


def _pin_findings(out: str) -> list[str]:
    """The named no-execution findings in one pytest run's output, de-duplicated
    in order of first appearance (#1691).

    A pin that did not RUN is not a pin that passed, and the reason
    `tests/test_dashboard_responsive.py` could report `6 skipped` with exit 0 for
    months is that nothing between a line in pytest's output and the rung's
    `12757 passed, 1 xfailed, 31 skipped` looked at it. However it is derived —
    #3143 derives the rail as the base tree's own count plus a headroom over the
    floor — the skip limit is a WHOLE-SUITE total: the ledger reported 39 skips on
    2026-10-22, which yields a rail of 47, so ten unexecuted pins sit inside the
    budget by construction, and the partial-run branch applies no floor at all.
    Surfacing the finding costs one clause of the detail.
    """
    if not out:
        return []
    seen: list[str] = []
    for line in PIN_FINDING_RE.findall(out):
        if line not in seen:
            seen.append(line)
    return seen


def _pyflakes(python: Path, root: Path, files: list[str]) -> set[str]:
    """Findings for `files`, normalized so line numbers do not create noise."""
    existing = [f for f in files if (root / f).exists() and f.endswith(".py")]
    if not existing:
        return set()
    r = _run([str(python), "-m", "pyflakes", *existing], cwd=root, timeout=300)
    return lint_findings.parse_pyflakes(r.stdout + r.stderr)


# The three normalisers moved to `app/lint_findings.py` so the aggregator can
# use them for post-edit diagnostics. It cannot import this module — that
# would pull the whole self-modification package into every tool call — and
# two private copies of "is this finding new?" is exactly how the gate and
# the model would come to disagree about the same edit.
_parse_tsc = lint_findings.parse_tsc
_node_env = lint_findings.node_env


def _tsc_findings(web: Path, timeout: float = 300) -> Counter:
    web = web.resolve()
    tsc = web / "node_modules" / ".bin" / "tsc"
    r = _run([str(tsc), "--noEmit", "-p", "."], cwd=web, env=_node_env(), timeout=timeout)
    return _parse_tsc(r.stdout + r.stderr)


#: Where a gate's scratch directories live: under the round, on disk, deleted
#: with the worktree. Never `/tmp`, and never a path read off a subprocess.
SCRATCH_SUBDIR = ("gate-state", "scratch")


def _scratch_dir(round_id: str, purpose: str) -> Path:
    """A fresh, empty directory this gate owns, or an exception. Never `''`.

    On 2026-09-29 the `static` rung built its scratch path as `Path(...)` over
    the stripped stdout of a `mktemp -d` subprocess. `/tmp` had run out of inodes
    (1,048,576 of 1,048,576 used, 99 GB of bytes free), so mktemp printed its
    error to stderr, exited 1, and left stdout EMPTY. `Path("")` is `Path(".")`,
    the gate's working directory — inherited from the aggregator, which
    supervisord starts in `~/lloyd`. The rung wrote the base copies of the
    changed files into the live tree, ran pyflakes over them, and then its
    `finally: shutil.rmtree(with_base, ignore_errors=True)` deleted the
    production checkout: `.git`, `.venvs`, `qmd`, every tracked file, in the
    seventeen seconds between 15:01:25 and 15:01:42 PDT. The rung PASSED,
    because `ignore_errors` swallowed the `rmdir('.')` that could not complete,
    and the `tests` rung then failed on the venv's python being gone. The same
    shape fits 2026-09-22, which was attributed to a fixture teardown that was
    never identified and whose gate `tests` rung had just errored on 24 nodes —
    what a full `/tmp` does to every `tmp_path` fixture.

    So: `tempfile.mkdtemp`, which raises when it cannot create the directory
    and otherwise returns a directory it CREATED, so an rmtree of it can only
    ever remove something new. And under the round dir, on disk, so `/tmp`'s
    state is not this gate's problem and the leftovers die with the round.
    """
    parent = W.round_dir(round_id).joinpath(*SCRATCH_SUBDIR)
    parent.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=f"{purpose}-", dir=parent))
    if not path.is_absolute() or path.resolve().parent != parent.resolve():
        raise RuntimeError(f"scratch dir landed outside {parent}: {path}")
    return path


def _drop_scratch(path: Path | str, round_id: str) -> None:
    """Remove a directory `_scratch_dir` made, and refuse anything else.

    The refusal is the point. A delete whose target is computed can be handed
    the wrong target, and the roots below are what a wrong target has actually
    been on this box: the working directory (2026-09-29), `Path.home()/"lloyd"`
    (2026-09-22). Raises rather than logging, because a rung that cannot clean
    up is a rung that should be read as broken, and `Gate._rung` records an
    exception as a FAILED rung.
    """
    raw = str(path or "")
    if raw in ("", ".", "..") or not Path(raw).is_absolute():
        raise RuntimeError(f"refusing to remove a relative or empty scratch path: {raw!r}")
    real = Path(raw).resolve()
    parent = W.round_dir(round_id).joinpath(*SCRATCH_SUBDIR).resolve()
    if real == parent or real.parent != parent:
        raise RuntimeError(f"refusing to remove {real}: not a scratch dir under {parent}")
    forbidden = {Path("/"), Path.home().resolve(), LIVE_ROOT.resolve(),
                 Path(W.WORK_ROOT).resolve(), W.round_dir(round_id).resolve()}
    try:
        forbidden.add(Path.cwd().resolve())
    except OSError:  # the cwd itself is gone — nothing to protect there
        pass
    if real in forbidden or any(root.is_relative_to(real) for root in forbidden):
        raise RuntimeError(f"refusing to remove {real}: it is or contains a protected root")
    shutil.rmtree(real, ignore_errors=True)


#: A gate child's `TMPDIR` lives here, one short directory per round, on disk.
#: Short because a Unix socket path is capped at 107 bytes and programs put their
#: sockets under TMPDIR: Chromium's singleton socket is
#: `$TMPDIR/.org.chromium.Chromium.XXXXXX/SingletonSocket`, 45 bytes past TMPDIR.
#: On 2026-09-29 the first cut used `<round>/gate-state/tmp` (64 bytes), every
#: Playwright test's Chromium aborted with "Socket path too long", and 65 core
#: dumps and a stream of crash toasts followed within fifteen minutes.
CHILD_TMP_DIRNAME = ".t"
#: Longest `TMPDIR` handed to a child. 107 - 45 leaves 62 for Chromium alone;
#: 48 keeps room for a deeper socket name than Chromium's.
MAX_CHILD_TMPDIR = 48
_CHILD_TMP_NAME = re.compile(r"^[0-9a-f]{10}$")
_CHILD_TMP_OWNER = ".owner"


def _child_tmp_root() -> Path:
    return Path(W.WORK_ROOT) / CHILD_TMP_DIRNAME


def _child_tmpdir(round_id: str) -> Path | None:
    """The round's own short `TMPDIR`, created, or None when no short one fits.

    `~/lloyd-work/.t/<10 hex of the round id>`: 36 bytes on this box. On disk,
    so a gate never spends `/tmp`'s inode budget (see `architecture/testing.md`
    "2026-09-29"), and short, so no socket under it outgrows `sun_path`. None
    — the child inherits the system temp dir, loudly — when the work root is so
    long that no name under it fits `MAX_CHILD_TMPDIR`; a long TMPDIR breaks
    every browser test, which is worse than the budget it protects.
    """
    import hashlib
    root = _child_tmp_root()
    path = root / hashlib.sha1(round_id.encode()).hexdigest()[:10]
    if len(str(path)) > MAX_CHILD_TMPDIR:
        print(f"[warn] {path} is {len(str(path))} bytes (> {MAX_CHILD_TMPDIR}); "
              f"children keep the system temp dir")
        return None
    path.mkdir(parents=True, exist_ok=True)
    (path / _CHILD_TMP_OWNER).write_text(str(W.round_dir(round_id)), encoding="utf-8")
    _prune_child_tmpdirs(keep=path)
    return path


def _drop_child_tmpdir(path: Path | str | None) -> bool:
    """Remove one directory `_child_tmpdir` made, and refuse anything else:
    it must be a real directory, a direct child of the child-tmp root, named by
    `_child_tmpdir`'s own pattern. False when refused or absent."""
    if not path:
        return False
    p = Path(path)
    root = _child_tmp_root()
    if (p.is_symlink() or not p.is_dir() or p.parent.resolve() != root.resolve()
            or not _CHILD_TMP_NAME.match(p.name)):
        return False
    shutil.rmtree(p, ignore_errors=True)
    return True


def _prune_child_tmpdirs(keep: Path | None = None) -> list[str]:
    """Drop child tmpdirs whose round dir is gone: a gate that was killed never
    reached the `finally` that removes its own."""
    root = _child_tmp_root()
    dropped: list[str] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return dropped
    for e in entries:
        if keep is not None and e == keep:
            continue
        try:
            owner = (e / _CHILD_TMP_OWNER).read_text(encoding="utf-8").strip()
        except OSError:
            continue           # no owner file: not ours to judge
        if owner and not Path(owner).exists() and _drop_child_tmpdir(e):
            dropped.append(e.name)
    return dropped


def _canary_lock_held() -> bool:
    """Whether another gate holds the canary ports right now. Probed by
    taking and at once releasing the lock, which is what `flock` offers."""
    try:
        S.Lock(S.GATE_CANARY_LOCK_PATH, owner="preflight-probe").acquire().release()
    except S.LockHeld:
        return True
    except OSError:
        return False
    return False


def _vite_build(web: Path, out_dir: Path, timeout: float = 600) -> tuple[bool, str]:
    web = web.resolve()
    vite = web / "node_modules" / ".bin" / "vite"
    r = _run([str(vite), "build", "--outDir", str(out_dir), "--emptyOutDir",
              "--logLevel", "error"], cwd=web, env=_node_env(), timeout=timeout)
    text = (r.stdout + r.stderr).strip()
    return r.returncode == 0, text[-900:]


def _vitest_run(web: Path, timeout: float = 600) -> tuple[bool | None, str]:
    """`(ok, tail)` for the frontend unit tests; `ok` is None when they cannot run.

    Until 2026-09-17 `web/` had no test runner at all, so a frontend clause
    had no node a gate could grade (#1199's mount cascade and polling
    interval). `vitest.config.ts` plus the binary means the tests exist and
    can run; either one missing is a skip that SAYS so, never a pass that
    looks like one — `node_modules` is untracked, and a box where nobody has
    run `npm install` since vitest was added must not fail every frontend
    round for it.
    """
    web = web.resolve()
    vitest = web / "node_modules" / ".bin" / "vitest"
    if not (web / "vitest.config.ts").exists():
        return None, "no web/vitest.config.ts"
    if not vitest.exists():
        return None, "vitest is not installed — run npm install in ~/lloyd/web"
    r = _run([str(vitest), "run", "--reporter=dot"], cwd=web, env=_node_env(), timeout=timeout)
    text = (r.stdout + r.stderr).strip()
    return r.returncode == 0, text[-900:]


#: The two `chrome-extension/` paths #3646 admits to `ALLOWED_GLOBS`, spelled as paths and
#: never as a `chrome-extension/` prefix: that directory also holds `manifest.json`, whose
#: blast radius is a browser permission rather than a build artifact.
CHROME_WORKER_SRC = "chrome-extension/src/background/service-worker.ts"
CHROME_WORKER_BUNDLE = "chrome-extension/dist/service-worker.js"
CHROME_VITE_CONFIG = "vite.chrome.config.ts"
CHROME_README = "chrome-extension/README.md"
CHROME_VERDICT_OK = "chrome bundle provenance ok"

#: What "the frontend changed" means, beside the `web/` prefix (#3770; #4171 added the panel
#: half). Its html has one fixed name so it joins the SET; its chunks are `[name]-[hash]` so
#: they can only be a PREFIX — a set of hashes expires on the first rebuild. What stays out is
#: what stays out of the grant: `manifest.json`, the README, `url.ts`.
FRONTEND_TRIGGER_PATHS: tuple[str, ...] = (
    CHROME_WORKER_SRC, CHROME_WORKER_BUNDLE, _cd.PANEL_HTML)
#: The one prefix, and the reason a path set is not the whole answer.
PANEL_TRIGGER_PREFIXES: tuple[str, ...] = (_cd.PANEL_ASSETS,)


def frontend_changed(paths) -> list[str]:
    """The one answer to "did the frontend change", for the two places that decide it.

    `rung_frontend`'s filter and `Gate._reuse_rule`'s frontend branch each spelled
    `p.startswith("web/")` to themselves until #3770 measured what that costs: `dc81f046`
    rewrote `chrome-extension/dist/service-worker.js` — the bytes Chrome actually loads —
    with zero `web/` paths in the diff, so the rung skipped and any later chrome-only commit
    reused its green instead of re-running. Both callers read this one predicate and one node
    patches it to watch both, because an edit that reaches only one leaves the other broken in
    silence. #4171 added the panel half, the same shape one commit later: see
    `chrome_dist.panel_path`.
    """
    return [p for p in paths if p.startswith("web/") or p in FRONTEND_TRIGGER_PATHS
            or p.startswith(PANEL_TRIGGER_PREFIXES)]


def _chrome_vite_build(web: Path, out_dir: Path, api_base: str,
                       timeout: float = 600) -> tuple[bool, str]:
    """Build the extension entries into `out_dir` with the chrome config (#3770 clause 1).

    Deliberately NOT `_vite_build` with one more flag: that helper builds the dashboard and
    has never passed `-c` at all (#3571's owed sentence, confirmed in the code at filing),
    and sharing it would let one build's flags decide the other's clause — including the
    `VITE_API_BASE`, which for the panel build comes from the environment and for this one
    comes from the README. `-c vite.chrome.config.ts` is the whole difference; cwd stays
    `web/` because the config resolves `__dirname` from there.

    `out_dir` MUST be a scratch directory. The config's `copyExtensionStatic().closeBundle`
    writes `dist/manifest.json` and `icons/` to the ABSOLUTE `chrome-extension/dist` no
    matter what `--outDir` says, and a build with the config's own default outDir overwrites
    the tracked panel chunks and dirties the worktree — which is why the node checks
    porcelain afterwards instead of assuming a temp outDir means nothing was touched.
    """
    web = web.resolve()
    vite = web / "node_modules" / ".bin" / "vite"
    env = _node_env()
    env["VITE_API_BASE"] = api_base
    r = _run([str(vite), "build", "-c", CHROME_VITE_CONFIG, "--outDir", str(out_dir),
              "--emptyOutDir", "--logLevel", "error"], cwd=web, env=env, timeout=timeout)
    text = (r.stdout + r.stderr).strip()
    return r.returncode == 0, text[-900:]


def chrome_bundle_provenance(worktree: Path, web: Path, round_id: str = "", *,
                             build=None, porcelain=None,
                             changed: list[str] | None = None) -> tuple[bool, str, dict]:
    """Prove the shipped bytes under `chrome-extension/dist/` are what the source builds.

    Returns the rung's `(ok, detail, data)` triple, so a failure reddens the frontend rung and a
    skip stays a skip. #3646's grant made the worker bundle writable by a round and the literals
    `tests/test_chrome_extension_manifest_tracked.py` harvest are satisfiable by hand, so a byte
    comparison against a fresh build is the only thing that tells ship from hand-authoring. One
    build buys both halves, and each is compared against the same `out_dir` (#3770, widened to the
    panel half by #4171). That half is compared BY CONTENT, not by name — a chunk's name is a hash
    of its bytes, so a matching name proves nothing about them — which inverts the false reason
    two files gave for skipping it, that the hashed names move on every build and a byte compare
    would sit permanently red: `41bc89de`'s second identical build left `chrome-extension/dist/`
    porcelain-clean, hashed names included. `chrome_dist.compare_panel_half` holds that rule and
    the exclusion of `dist/manifest.json` and `icons/`, which the copy plugin writes to the
    ABSOLUTE dist and which the porcelain leg below alone owns. `changed` decides whom a
    disagreement REFUSES: a leg blocks only a round whose own diff ships its bytes, and elsewhere
    the verdict is RECORDED beside its byte counts, the bar to a block being #4171's ten rounds
    naming a panel path with zero. `build` and `porcelain` are injectable for the red legs.
    """
    build = build or _chrome_vite_build
    porcelain = porcelain or _cd.porcelain_paths
    worktree = Path(worktree)
    web = Path(web)
    # ONE value for both `_scratch_dir` and `_drop_scratch`: the two recompute the round's
    # scratch parent independently, and `_drop_scratch` refuses a path whose parent is not
    # the parent it derives. A default applied at the call site only would therefore raise
    # inside the cleanup on every unit-test call that passes no round id — and `Gate._rung`
    # records an exception as a FAILED rung, so the node would red on its own teardown.
    round_id = round_id or "chrome-provenance"
    vite = web / "node_modules" / ".bin" / "vite"
    if not vite.exists():
        return True, (f"chrome bundle provenance skipped: {vite} is not there, so the "
                      "extension cannot be built here and a mismatch would be the missing "
                      "install, not a hand-edited bundle"), {
            "skipped": True, "reason": "no web/node_modules/.bin/vite"}
    api_base = _cd.api_base_from_readme(worktree)
    if not api_base:
        return True, (f"chrome bundle provenance skipped: {CHROME_README} carries no "
                      "VITE_API_BASE, so the base the shipped bundle was baked with is "
                      "unknown and the build would bake '/api' instead"), {
            "skipped": True, "reason": "no VITE_API_BASE in chrome-extension/README.md"}

    out_dir = _scratch_dir(round_id, "vite-chrome")
    started = time.time()
    ok, tail = build(web, out_dir, api_base)
    seconds = time.time() - started
    data = {"chrome_build_seconds": round(seconds, 2), "chrome_api_base": api_base}

    def ships(*names: str) -> bool:
        """Does this diff ship bytes in these halves? `changed=None`: every round does."""
        if changed is None:
            return True
        prefixes = tuple(n for n in names if n.endswith("/"))
        return any(p in names or p.startswith(prefixes) for p in changed)

    # A build that will not run is not a byte disagreement. It is the config, a source file
    # it imports, or the install — all of them defects the round that broke them owns — so
    # this arm refuses whatever `changed` says, unlike the two legs below it.
    if not ok:
        _drop_scratch(out_dir, round_id)
        return False, f"chrome bundle build failed in {seconds:.1f}s: {tail[-500:]}", data

    produced = out_dir / "service-worker.js"
    tracked = worktree / CHROME_WORKER_BUNDLE
    if not produced.is_file():
        _drop_scratch(out_dir, round_id)
        return False, (f"chrome bundle build produced no service-worker.js in {out_dir} "
                       f"(found: {sorted(p.name for p in out_dir.iterdir())[:8]}); "
                       f"{CHROME_WORKER_BUNDLE} cannot be attributed to any build"), data
    if not tracked.is_file():
        _drop_scratch(out_dir, round_id)
        return False, (f"the build wrote service-worker.js but {CHROME_WORKER_BUNDLE} is "
                       "not in the worktree: a round deleted the file Chrome loads"), data

    produced_bytes = produced.read_bytes()
    tracked_bytes = tracked.read_bytes()
    data.update({"chrome_produced_bytes": len(produced_bytes),
                 "chrome_tracked_bytes": len(tracked_bytes)})
    # BOTH halves are compared on every run and `ships()` decides afterwards whom to refuse.
    # The order is load-bearing: a refusal hands the reader this node's dict FLAT, so a leg
    # that gave up first would delete the other half's byte counts from the ledger row.
    panel_ok, panel_detail, panel_data = _cd.compare_panel_half(
        worktree, out_dir, api_base=api_base, changed=changed)
    data.update(panel_data)
    worker_detail = ""
    if produced_bytes != tracked_bytes:
        worker_detail = (
            f"{CHROME_WORKER_BUNDLE} is not what the tracked source builds: a fresh "
            f"`vite build -c {CHROME_VITE_CONFIG}` produced {len(produced_bytes)} bytes "
            f"and the tracked file is {len(tracked_bytes)}. "
            f"{_cd.rebuild_command(api_base, CHROME_WORKER_BUNDLE)}. The literals "
            "tests/test_chrome_extension_manifest_tracked.py harvest are satisfiable by "
            "hand; these bytes are not.")
        if ships(CHROME_WORKER_SRC, CHROME_WORKER_BUNDLE):
            _drop_scratch(out_dir, round_id)
            return False, worker_detail, data
        data["chrome_worker_would_red"] = True
    if not panel_ok:
        _drop_scratch(out_dir, round_id)
        return False, panel_detail, data

    dirty = porcelain(worktree, "chrome-extension/")
    _drop_scratch(out_dir, round_id)
    if dirty:
        if ships(CHROME_WORKER_SRC, CHROME_WORKER_BUNDLE, _cd.PANEL_HTML,
                 _cd.PANEL_ASSETS):
            return False, (
                f"the chrome build left {len(dirty)} path(s) dirty under "
                f"chrome-extension/: {dirty[:6]}. The build's copy plugin rewrites "
                "`dist/manifest.json` and `icons/` at their absolute paths whatever "
                "--outDir says, so a diff here means the build output and the tracked "
                "bytes disagree — commit what it produced or the bundle Chrome loads is "
                "not the bundle the gate just built."), data
        data["chrome_porcelain_would_red"] = True
    parts = [f"chrome bundle provenance: {CHROME_WORKER_SRC} built by a fresh "
             f"`vite build -c {CHROME_VITE_CONFIG}` matches {CHROME_WORKER_BUNDLE} "
             f"byte-for-byte ({len(tracked_bytes)} bytes) in {seconds:.1f}s"]
    if worker_detail:
        parts.append(f"RECORDED not refused (no worker path in this diff): {worker_detail}")
    if panel_detail:
        parts.append(panel_detail)
    parts.append(f"chrome build left {len(dirty)} path(s) dirty under chrome-extension/, "
                 f"RECORDED not refused: {dirty[:6]}" if dirty
                 else "chrome-extension/ porcelain-clean after the build")
    recorded = sorted(k for k in data if k.endswith("_would_red"))
    data["chrome_verdict"] = (CHROME_VERDICT_OK if not recorded
                              else "recorded, not blocking: " + ", ".join(recorded))
    return True, "; ".join(parts), data


def engine_reachable(root: Path, timeout: float = 4.0) -> tuple[bool, str]:
    """Is the default model's endpoint answering? Decides whether `skip_smoke` holds.

    `skip_smoke` exists for a machine with no vLLM. It is not a discretionary
    "this round does not need a real turn" switch, but nothing enforced that,
    and on 2026-09-08 round SM_20260908_165950 passed it while the engine was
    up — the same turn then ran four bench tasks and a 20-query eval through
    that very endpoint. The gate recorded seven rungs and said nothing about
    the eighth, so the promotion record for a 66% rewrite of the operating
    contract showed no live turn and no gap where one should have been.

    Reads `config.yaml` raw rather than `app.config.CONFIG`, for the same
    reason `canary_config` does: the gate must not import the application it
    is judging.
    """
    try:
        import urllib.request

        import yaml

        raw = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8")) or {}
        alias = (raw.get("model") or {}).get("default") or "primary"
        base = ((raw.get("models") or {}).get(alias) or {}).get("base_url") or ""
        if not base:
            return False, f"no base_url for model {alias!r} in config.yaml"
        url = base.rstrip("/") + "/v1/models"
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            return 200 <= resp.status < 300, f"{url} answered {resp.status}"
    except Exception as exc:  # noqa: BLE001 — unreachable is the answer, not an error
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"


#: One count on a pytest summary line, in the order pytest's own writer emits them.
#: `deselected` and `warnings` are in the LINE pattern because pytest puts them in
#: that line and the anchor has to match the whole of it; they are in
#: `_PYTEST_COUNT_WORDS` with no key precisely because they are not test counts, and
#: `xpass` is here so a line carrying one is still recognised as a summary line
#: rather than silently skipped over for the next candidate.
_PYTEST_SUMMARY_COUNT = (r"\d+ (?:failed|passed|errors?|skipped|deselected|"
                         r"xfail\w*|xpass\w*|warnings?)")

#: A run's OWN summary line, matched at line start and requiring the trailing
#: ` in <duration>` that only that line carries (pytest renders the duration with
#: `_pytest.terminal.format_session_duration`, which is `745.26s` under a minute and
#: `745.26s (0:12:25)` over it — a 745-second suite run is the normal case here, so
#: the parenthetical is not optional to get right). `pytest -q` drops the `=` padding
#: a full run wraps it in, so both are allowed.
#:
#: This anchor exists because the counts used to be five independent `re.search`
#: calls over the WHOLE run's output, and a red test can put another pytest run's
#: summary line in that output at line start: `tests/test_gate_parallel_tests.py`
#: runs a child pytest and prints or asserts its tail (`{text[-1500:]}`), and
#: pytest echoes a failing test's stdout verbatim under `Captured stdout call`. So
#: the FIRST `12 passed` in the text was the CHILD's, and `rung_tests` compared that
#: against `PYTEST_MIN_COLLECTED`: round SM_20261005_175752's first gate recorded
#: `passed 12 / collected 24` and was refused with "only 24 tests collected (floor
#: 1000)", while its sibling rounds on the same base recorded collected in the
#: 16,000s. Last-match, one line, all five counts out of it. Pinned by
#: tests/test_gate_tests_rung_parse.py, including a node that spawns a real child
#: pytest rather than describing one.
_PYTEST_SUMMARY_LINE_RE = re.compile(
    rf"^[= ]*{_PYTEST_SUMMARY_COUNT}(?:, {_PYTEST_SUMMARY_COUNT})*"
    r" in [0-9.:]+s(?: \([0-9:]+\))?[= ]*$",
    re.M)

#: Per count word, the key it feeds. Deliberately no `deselected`, `warnings` or
#: `xpass` entry: `collected` stays the sum of what the run reports having RUN plus
#: SKIPPED, exactly as the pre-anchor code summed it, so moving the anchor does not
#: quietly re-calibrate the floors it is compared against.
_PYTEST_COUNT_WORDS = {"failed": "failed", "passed": "passed", "error": "errors",
                       "errors": "errors", "xfailed": "xfailed",
                       "skipped": "tests_skipped"}

_PYTEST_BLOCK_COUNT_RE = re.compile(r"(\d+) (failed|passed|errors?|skipped|xfail\w*)")

#: pytest's own collection report (`collected 16294 items`), when the invocation
#: printed one. `-q` — the shape this rung uses — prints NO such line, which is why
#: the fallback below was the only path in production and why the missing anchor went
#: unnoticed. Pinned as an assertion, not a comment, in
#: tests/test_gate_tests_rung_parse.py::test_the_real_serial_run_and_a_child_summary_inside_it.
_PYTEST_COLLECTED_RE = re.compile(r"collected (\d+) item")

#: The first line that is TEST OUTPUT rather than pytest's header: a progress row
#: (`........  [100%]`, `[ 20%]`, xdist's `[gw3] ...`), a `FAILURES`/`ERRORS`/
#: `short test summary info` banner, or a `Captured stdout call` section header.
#: Everything at or after it belongs to whatever the tests printed, and a nested
#: pytest run's `collected N items` can only reach this output from inside one of
#: those — a child's summary is echoed under `Captured stdout call` at column 0, or
#: quoted in an `E   ` assertion line, both of which sit behind such a marker. So a
#: collection figure found BEFORE this line is the run's own; one found after it is
#: somebody else's. Without the cut, a red node that echoes a NON-`-q` child (which
#: does print a collection report) inside the `-q` parent this rung runs would hand
#: the child's `collected` straight to `PYTEST_MIN_COLLECTED` — the same defect this
#: function was fixed for, in the one shape the summary-line anchor does not cover.
#: Pinned by `test_a_nested_child_that_prints_its_own_collection_report` in
#: tests/test_gate_tests_rung_parse.py.
_PYTEST_TEST_OUTPUT_RE = re.compile(
    r"^=+ (?:FAILURES|ERRORS|short test summary info) =+$"
    r"|^-+ Captured \w+ (?:call|setup|teardown) -+$"
    r"|^\s*\.*\s*\[\s*\d+%\]"
    r"|^\[gw\d+\]",
    re.M)


def _pytest_collection_figure(text: str) -> "int | None":
    """The collection count THIS run reported, or None if it reported none.

    Searched only in the text before the first piece of test output, and FIRST-match
    within that region: pytest writes its own report in the header, ahead of any test
    echoing anything.
    """
    cuts = [m.start() for m in _PYTEST_TEST_OUTPUT_RE.finditer(text)]
    head = text[:min(cuts)] if cuts else text
    m = _PYTEST_COLLECTED_RE.search(head)
    return int(m.group(1)) if m else None


def _pytest_summary_block(text: str) -> str:
    """The last summary line in TEXT — the run's own — or "" when it printed none.

    Last, not first: a child pytest's summary reaches this output before the parent
    finishes, never after (`_parse_pytest_summary`'s comment says how). A run that
    died before printing its own summary gets "", and every count stays zero, which
    is the fail-closed answer: that run did not run its suite either.
    """
    found = _PYTEST_SUMMARY_LINE_RE.findall(text)
    return found[-1] if found else ""


def _parse_pytest_summary(text: str) -> dict:
    """Pull counts out of pytest's summary line — the RUN's OWN summary line.

    The skipped COUNT is `tests_skipped`, not `skipped`, and the rename is the
    whole of a real bug. `_rung` records a rung as skipped from
    `data["skipped"]`, and `rung_tests` returns these counts as its data — so
    a suite with three skipped tests recorded the entire `tests` rung as
    "skipped" on the ledger. The scorecard reads that field, which made a
    round that ran its whole suite indistinguishable from one that never ran
    it.

    All five counts come from ONE block, `_pytest_summary_block`, and never from
    five searches over the whole text: one line that names a child run's numbers
    must not be able to half-fill this dict, because a rung reading
    `passed 16200 / tests_skipped 10` is reading two different runs and no floor
    check catches that.
    """
    out: dict = {"passed": 0, "failed": 0, "errors": 0, "xfailed": 0,
                 "tests_skipped": 0, "collected": 0}
    block = _pytest_summary_block(text)
    for number, word in _PYTEST_BLOCK_COUNT_RE.findall(block):
        key = _PYTEST_COUNT_WORDS.get(word)
        if key:
            out[key] = int(number)
    emitted = _pytest_collection_figure(text)
    if emitted is not None:
        # The figure from the HEADER region, which is the opposite direction from the
        # summary line and for the same underlying reason: a run's own figures bracket
        # it — pytest writes the collection report in its header, before any test has
        # echoed anything, and its summary line last. Anything between them belongs to
        # whatever a test printed, including a child pytest's own `collected 3 items`.
        out["collected"] = emitted
    elif block:
        # No collection figure was emitted (`-q`), so derive it from the counts on
        # the run's own summary line. Never from prose outside that line.
        out["collected"] = (out["passed"] + out["failed"] + out["xfailed"]
                            + out["errors"] + out["tests_skipped"])
    # Carried on every branch, because a named no-execution finding is a fact about
    # the run and not about its exit code: it has to reach the rung that PASSED
    # (#1691), and `_re_run_parallel_failures` copies this dict, so the finding
    # survives the serial re-run too.
    out["pin_findings"] = _pin_findings(text)
    return out


# Every rollback and every abort this loop has performed has been a false
# positive, and the `tests` rung has its own version of that failure: on
# 2026-09-08 three rounds aborted on the same three pre-existing failures, and
# because `implemented_ids` counts any finished round as the item's one
# attempt, #361, #370 and #376 were consumed by breakage none of them wrote.
# The fix landed seven hours after the last of them and nothing went back.
#
# So the rung asks a second question when it fails: do these exact tests
# already fail at the base this round branched from, where the diff under test
# is absent? Until 2026-09-24 a yes still blocked the promotion ("landing onto
# a red tree would give the guardian's observation window a broken baseline").
# It does not: the guardian never runs pytest. A yes now PASSES the rung with
# the ids recorded and the breakage filed as a `red-tree` item (see
# `Gate._tests_failed`); what a red tree cost was 157 rounds a week.
EXTERNAL_PROBE_TIMEOUT = 600.0

# The `-m` expression every pytest invocation in this module carries, in one place because the
# three sites below must agree and an argv is not something a typo survives quietly.
#
# `not live_vault` is the pre-existing half: those assertions read the live ~/obsidian vault,
# which no round under test controls, so on a hard rung they would fail the next author for the
# previous writer's change (see tests/test_prompt_surface_guard.py, which pins the seam).
#
# `not fault_injection` is #644 clause 4: the degradation matrix's rows bind fixture ports and
# write temp state files, and this rung runs `pytest -q` on a box whose worker pool may be live
# serving Alan. They are excluded from the gate, never from the suite — anything that runs
# without a narrowing `-m` still reaches them. The marker is deliberately NOT registered in
# pytest.ini: that file is a path this loop may not write, and #644's acceptance check requires
# the suite to land without editing it, so this expression is the only place the exclusion could
# live, which is exactly why it is pinned (tests/test_degradation_contract.py asserts it carries
# the marker the rows apply). Selection does not depend on registration either way — `-m`
# matches marks applied to an item, not names listed in `ini` — so the unregistered name costs
# one PytestUnknownMarkWarning and buys a harmless term in a candidate tree that predates
# tests/degradation/, where it must match nothing rather than error.
#
# It has to be ONE argument rather than two `-m` flags: pytest's `-m` is `store`, so a second
# occurrence replaces the first and would silently drop the `live_vault` exclusion.
TESTS_MARK_EXPR = "not live_vault and not fault_injection"


def _failed_node_ids(text: str, root: Path | None = None) -> list[str]:
    """Node ids from pytest's short test summary, in order, deduplicated.

    Both `FAILED tests/x.py::test_y - AssertionError` and the bare
    `ERROR tests/x.py` a collection failure emits are node ids pytest will
    accept back on a command line, which is what the base probe needs.

    With a `root` the tokens are additionally checked against the tree the run
    happened in. Without one, the shape rule in `_split_node_ids` is all there
    is — the same function reads a saved `gate.json` transcript, where there is
    no tree left to ask. What gets refused, and why it has to be, is there.
    """
    return _split_node_ids(text, root)[0]


def _split_node_ids(text: str,
                    root: Path | None = None) -> tuple[list[str], list[str]]:
    r"""`(node ids, refused tokens)` from pytest's summary, each in order, deduplicated.

    The second list exists because of one string. On 2026-10-18 and 2026-10-19
    three rounds' `tests` rung collected
    `lloyd-workers.fleet_watchdog:fleet_watchdog.py:1613` as if it were a node
    id. It is not one: pytest prints a captured log record inside a failing
    node's report as `ERROR    <logger>:<file>.py:<line> <message>`, and that
    record's logger location survives `(\S+)` looking exactly like a file —
    because it names one. The only guard here was `if ".py" not in nid`, whose
    premise ("a node id always names a file") is precisely what the fragment
    defeats. So it went into the serial retry's argv as a FILE, pytest validates
    every argument before it collects anything, and the retry died with
    `ERROR: file or directory not found` and `no tests ran in 0.00s` at exit 4.
    The genuinely failing file listed beside it was never judged, which left the
    rung only ever able to say `pytest's output named no failing node, so this
    rung cannot say which tests broke` with `failed_node_ids: []` — a red rung
    naming nothing, and so excusable as neither flaky nor pre-existing.
    SM_20261018_013732 died on that verdict (#2932); SM_20261019_002125 and
    SM_20261019_002342 each spent two attempts on it (#2999).

    The tail of that token is a source line, and it MOVES — the same alert read
    `fleet_watchdog.py:1595` on 2026-10-18 — so no list of literals can hold.
    The rule is structural instead. A token is a node id when:

      * it contains `::`, pytest's own node syntax, which no log record emits; or
      * `root` is given and the token names a path that exists in it. That is
        what keeps the collection-error form `ERROR tests/x.py`, which has no
        `::` and which MUST keep being retried — a tree that will not collect is
        the one thing this guard may never swallow; or
      * `root` is absent and the token carries no `:` outside a `::`, which is
        the logger location's shape (`name:file.py:line`). With no tree to ask,
        shape is the only evidence there is, and this is the conservative side of
        it: a refused token is recorded and readable in the report, while a
        retried phantom costs a verdict to every real node beside it.

    A token that resolves through `..` to outside `root` is still passed, because
    pytest would run it too; the guard is about whether the thing is addressable,
    not about whether it is inside the tree.
    """
    kept: list[str] = []
    refused: list[str] = []

    def _one(bucket: list[str], nid: str) -> None:
        if nid not in bucket:
            bucket.append(nid)

    for raw in text.splitlines():
        m = re.match(r"^(?:FAILED|ERROR)\s+(\S+)", raw.strip())
        if not m:
            continue
        nid = m.group(1)
        # Prose guard, unchanged: pytest writes "ERROR" in other contexts, and a
        # node id always names a file. Naming one, though, is not the same as
        # being one — see the second paragraph above.
        if ".py" not in nid:
            continue
        if "::" in nid:
            _one(kept, nid)
        elif root is not None:
            _one(kept if (root / nid).exists() else refused, nid)
        elif ":" not in nid:
            _one(kept, nid)
        else:
            _one(refused, nid)
    return kept, refused


def _merge_pytest_counts(runs: list[dict]) -> dict:
    """Add up several `_parse_pytest_summary` results as one run's counts.

    Needed the moment the serial retry became one invocation PER FILE (#2999, see
    `_run_suite`): the rung's floors (`PYTEST_MIN_PASSED`, `PYTEST_MAX_SKIPPED`)
    and its `still` arithmetic read a single dict, so N runs have to arrive as one
    or a retry over four files reports a suite of one file's size.

    The six numbers add; `pin_findings` unions in first-seen order, because a
    no-execution finding is a fact about a file and the retry now asks file by
    file. `collected` is summed rather than re-derived, and that is honest only
    because each input derived its own from its own summary line — a file whose
    run printed no summary contributes zeros, which is the same fail-closed answer
    `_parse_pytest_summary` gives a run that died before reporting.
    """
    out: dict = {"passed": 0, "failed": 0, "errors": 0, "xfailed": 0,
                 "tests_skipped": 0, "collected": 0, "pin_findings": []}
    for counts in runs:
        for key in ("passed", "failed", "errors", "xfailed", "tests_skipped",
                    "collected"):
            out[key] += int(counts.get(key) or 0)
        for finding in counts.get("pin_findings") or []:
            if finding not in out["pin_findings"]:
                out["pin_findings"].append(finding)
    return out


# ── what a red node's own output looks like, and how much of it is kept ──────
#
# Why this exists (#2876): the `tests` rung persisted node ids and a 15-line
# pytest tail. The tail is the tail of the LAST file's output — under `-q` the
# traceback section sits ABOVE it and was never reached — and on the
# PASS-because-pre-existing branch, the branch an inherited red takes, no
# output text reached disk at all. So round SM_20261017_015755 had five node
# ids for `tests/test_vault_sync_refusals.py` and nothing else; its author
# concluded they were red because they read the live vault, filed #2875 on that,
# and the real error — `FileNotFoundError: [Errno 2] No such file or directory:
# 'bash'`, from an unrestored `os.environ["PATH"]` write two files away in
# `tests/test_supply_chain_inventory.py` — surfaced only when the review rung's
# model re-ran the pair by hand. A node id names a test; it never says why it
# is red.
#
# Kept per node: the `FAILED`/`ERROR` header line the short summary printed for
# that node, then its own `E `-prefixed assertion/error lines. Per node a
# couple of KB covers the header, the `E ` lines and the crash; in total this is
# the most a `gate.json` may grow by, so the file stays parseable with a
# hundred failing nodes. `detail` is NOT one of these places — the runner caps
# it at `DETAIL_MAX_CHARS` (`_clip_detail`), which is how #2726's verdict lost
# its own tail.
FAILURE_EXCERPT_MAX_CHARS = 2000
FAILURE_EXCERPTS_MAX_CHARS = 16000

#: The file the base probe writes ITS excerpts to (#2876), under
#: `base_probe_excerpts_path` — the round's ARTIFACT directory, the one holding
#: `gate.json`. The probe's worktree and its fresh data root are `shutil.rmtree`d
#: in the probe's own `finally`, so a body written under either of them dies with
#: the attribution it was supposed to support, and the only witness to "this
#: failure predates your diff" is a count again. Hence a caller-supplied path
#: outside `scratch`, which is how the parameter is spelled.
#:
#: `round_dir` is the word to be careful of here: `worktree.round_dir` is
#: `~/lloyd-work/<id>` — the round's WORKING tree, deleted by `worktree.remove()`
#: and reclaimed by the retention sweep — while `state.ROUNDS_DIR/<id>` is where
#: its report lives and what `land` reads. They share a name and only one of them
#: outlives the round, which the first cut of this got wrong: the bodies it wrote
#: under `~/lloyd-work` were swept with the worktree, i.e. the same defect one
#: directory level up.
BASE_PROBE_EXCERPTS_FILE = "base-probe-failures.json"


def base_probe_excerpts_path(round_id: str) -> Path | None:
    """The round-directory file the base probe writes its failure bodies to, or
    None when there is no round directory to write it into.

    `state.ROUNDS_DIR`, not `worktree.round_dir`: see the comment on
    `BASE_PROBE_EXCERPTS_FILE`. Spelled as a function, like
    `state.gate_marker_path` and `state.land_marker_path` spell their own, so the
    tests can move the store by moving `ROUNDS_DIR` and the rung has no idea it
    was moved.

    The `is_dir()` test is not decoration. A round's artifact directory exists
    before its ladder starts — `run_spec.yaml` is written at round start and the
    `gate.running` marker before the gate — so by the time the `tests` rung runs a
    suite it is there in every real path; and a store that answers None when it is
    absent is a store that never `mkdir`s round state for its own convenience. A
    test that stood a Gate but no round therefore writes nothing anywhere, which
    matters because every Gate test in the suite reuses half a dozen round ids.
    """
    d = S.ROUNDS_DIR / round_id
    return d / BASE_PROBE_EXCERPTS_FILE if d.is_dir() else None


#: Sidecar for the by-NODE probe of a file this round touched (#4649). A sidecar
#: and not the same file because `write_failure_excerpts` writes whole: one
#: `excerpts` dict rewritten by the second run would silently delete the first
#: run's bodies, which is the exact loss #2876 exists to prevent. Two runs, two
#: files, each named by the rung's own note.
BASE_PROBE_NODE_EXCERPTS_FILE = "base-probe-node-failures.json"


def base_probe_node_excerpts_path(round_id: str) -> Path | None:
    """The sidecar's path, under the same `is_dir()` rule as
    `base_probe_excerpts_path` — see it for why that test is not decoration."""
    d = S.ROUNDS_DIR / round_id
    return d / BASE_PROBE_NODE_EXCERPTS_FILE if d.is_dir() else None

#: What an over-budget body says about itself. A cut that leaves no trace is a
#: body that reads as complete, and the whole point of the store is a body a
#: reader can trust.
_EXCERPT_CUT_NOTE = " …[excerpt clipped at {limit} chars]"

#: One per-test section rule inside pytest's traceback region. Normally padded
#: on both sides (`__________ test_x __________`), but pytest shrinks the padding
#: to a single underscore per side when the title is longer than the terminal, so
#: the underscore count cannot be a floor — pinned against real output by
#: tests/test_automod_gate.py::test_a_long_node_name_whose_section_rule_lost_its_padding.
#: The whitespace required after the underscores is what keeps a bare rule line
#: (a section separator with no title) from being read as a boundary.
_PYTEST_SECTION_RULE_RE = re.compile(r"^_+\s+(\S(?:.*\S)?)\s*_+$", re.M)
#: pytest's traceback region: `ERRORS` and `FAILURES`, in that order, closed by
#: the short-summary banner. Everything the rules above split lives inside it, so
#: a test that prints a rule-looking line in its own captured output OUTSIDE this
#: region cannot cut a block.
_PYTEST_TROUBLE_BANNER_RE = re.compile(r"^=+ (?:FAILURES|ERRORS) =+$", re.M)
_PYTEST_SUMMARY_BANNER_RE = re.compile(r"^=+ short test summary info =+$", re.M)
#: An assertion/error line: `E` alone, or `E` plus whitespace — `E       assert
#: False`, `E   ModuleNotFoundError: …`. Not `ERROR …`, which is a summary header,
#: and not an indented source line.
_PYTEST_E_LINE_RE = re.compile(r"^E(?:\s.*)?$")


def _failure_blocks(text: str) -> list[tuple[str, str]]:
    """`(section title, body)` per failing node in pytest's traceback output.

    Empty when the run printed no traceback region at all — `--tb=no`, a worker
    that died before reporting, a pytest that never started. Callers then fall
    back to the header line, which still names the node and carries the crash
    message the summary printed.
    """
    opened = _PYTEST_TROUBLE_BANNER_RE.search(text)
    if not opened:
        return []
    region = text[opened.end():]
    closed = _PYTEST_SUMMARY_BANNER_RE.search(region)
    if closed:
        region = region[:closed.start()]
    parts = _PYTEST_SECTION_RULE_RE.split(region)
    out: list[tuple[str, str]] = []
    # `split` with one capture group yields [pre, title, body, title, body, …].
    for i in range(1, len(parts) - 1, 2):
        title, body = parts[i].strip(), parts[i + 1]
        if title:
            out.append((title, body))
    return out


def _node_names(node_id: str) -> tuple[str, str, str]:
    """`(file, leaf, dotted)` for a node id: the path it lives in, its last `::`
    component, and the class-qualified name (`TestGroup::test_x` →
    `TestGroup.test_x`) as pytest spells it in a section title. A bare-file id
    (`ERROR tests/x.py`, a collection failure) has no leaf."""
    f, _, rest = node_id.partition("::")
    parts = [p for p in rest.split("::") if p]
    leaf = parts[-1] if parts else ""
    dotted = ".".join(parts[1:]) if len(parts) > 1 else leaf
    return f, leaf, dotted


def _failure_excerpts(text: str, node_ids: list[str], *,
                      per_node: int | None = None,
                      total: int | None = None) -> dict[str, str]:
    """Per-node failure bodies from one pytest run's output, keyed by node id.

    Attribution is by section title, in three tightening passes, because the
    title is the only thing in a traceback block that names the test: first the
    exact name (`test_x`, `TestGroup.test_x`, `test_x[1]`), so a parametrised
    node cannot steal its own non-parametrised sibling's block; then a title that
    CONTAINS the name alongside the node's own file (`ERROR at setup of test_x`);
    then a block whose body carries both the name and the file, which is what a
    rule truncated by the terminal width still gives. A node nothing claimed
    still gets its header line, so the store never answers "not red" for a node
    the summary named. If exactly one block and one node are unclaimed, they are
    paired: that is the single-failure run, and with nothing else left there is
    nothing to confuse it with.

    Both budgets announce themselves instead of cutting silently: a body over
    `per_node` ends in `_EXCERPT_CUT_NOTE`, and a node the total could not hold
    is left OUT of the dict for the caller to name as unstored (`write_failure_
    excerpts`' `unstored`, the rung's `failure_excerpts_unstored`) — because a
    red node silently absent reads as a node that passed, and because a
    placeholder body would break the one promise the total makes: that it bounds
    what this dict costs. An id list is the shape `data` already carries
    unbounded (`failed_node_ids`, `parallel_only_failures`); a body is what needs
    a ceiling. The budgets are read from the module here rather than bound as
    defaults, so a test can stand more red nodes above a smaller one.
    """
    per_node = FAILURE_EXCERPT_MAX_CHARS if per_node is None else per_node
    total = FAILURE_EXCERPTS_MAX_CHARS if total is None else total
    headers: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^(?:FAILED|ERROR)\s+(\S+)", line)
        if m and ".py" in m.group(1):
            headers.setdefault(m.group(1), line)
    blocks = _failure_blocks(text)
    owner: dict[int, str] = {}

    def claim(i: int, nid: str) -> None:
        owner[i] = nid

    def free(i: int) -> bool:
        return i not in owner

    for nid in node_ids:
        _f, leaf, dotted = _node_names(nid)
        for i, (title, _body) in enumerate(blocks):
            if free(i) and (title == leaf or (dotted and title == dotted)):
                claim(i, nid)
                break
    for nid in node_ids:
        f, leaf, _d = _node_names(nid)
        for i, (title, body) in enumerate(blocks):
            if not free(i):
                continue
            if leaf and leaf in title and (f in title or f in body):
                claim(i, nid)
                break
            if not leaf and (f in title or f in body):
                claim(i, nid)
                break
    for nid in node_ids:
        f, leaf, _d = _node_names(nid)
        if not leaf:
            continue
        for i, (_title, body) in enumerate(blocks):
            if free(i) and leaf in body and f in body:
                claim(i, nid)
                break
    left_blocks = [i for i in range(len(blocks)) if free(i)]
    left_nodes = [n for n in node_ids if n not in owner.values()]
    if len(left_blocks) == 1 and len(left_nodes) == 1:
        claim(left_blocks[0], left_nodes[0])

    by_node = {nid: blocks[i][1] for i, nid in owner.items()}
    out: dict[str, str] = {}
    used = 0
    for nid in node_ids:
        lines = [headers.get(nid) or f"FAILED {nid}"]
        body = by_node.get(nid)
        if body:
            lines += [ln.rstrip() for ln in body.splitlines()
                      if _PYTEST_E_LINE_RE.match(ln)]
        excerpt = "\n".join(lines)
        if len(excerpt) > per_node:
            note = _EXCERPT_CUT_NOTE.format(limit=per_node)
            excerpt = excerpt[:max(0, per_node - len(note))].rstrip() + note
        if used + len(excerpt) > total:
            continue                      # named as unstored by the caller
        used += len(excerpt)
        out[nid] = excerpt
    return out


def unstored_failure_nodes(node_ids: list[str], stored: dict[str, str]) -> list[str]:
    """The red nodes the total budget could not hold, in the order the summary
    named them (#2876). Every red node is therefore either a body or a name here,
    and never simply missing: a node missing from BOTH is a node that passed."""
    return [n for n in node_ids if n not in stored]


def write_failure_excerpts(path: Path | str, text: str, node_ids: list[str], *,
                           source: str,
                           per_node: int | None = None,
                           total: int | None = None) -> dict[str, str]:
    """Extract `text`'s per-node bodies and persist them to PATH; return what
    was stored ({} when there was nothing to store, or the write failed).

    The file names what it could not hold alongside what it does (`unstored`), so
    a reader of a bounded store is never left to infer which red nodes are absent
    and why. It is written for a red run whose total held nothing at all, because
    "these nodes were red and no body fit" is a fact worth keeping and not a
    missing file.

    Diagnostics only, so a write that cannot happen is a warning and never a
    verdict: an unwritable path must not turn a probe that answered into one
    that did not, and must not cost a round its exemption.
    """
    excerpts = _failure_excerpts(text, node_ids, per_node=per_node, total=total)
    if not excerpts and not node_ids:
        return {}
    payload = {"schema": 1, "source": source,
               "excerpts": excerpts,
               "unstored": unstored_failure_nodes(node_ids, excerpts)}
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — a body store is never the gate's verdict
        print(f"[warn] could not store failure excerpts in {path}: "
              f"{type(exc).__name__}: {exc}")
        return {}
    return excerpts


def _classify_test_failure(node_ids: list[str],
                           base_failed: set[str]) -> tuple[bool, list[str]]:
    """`(external, new)` — a delta, for the same reason the pyflakes rung is one.

    A failure absent from the base is this round's. A failure present at the
    base predates it. External means *every* failure reproduces: one new
    failure alongside twenty old ones is still a round that broke something,
    and the exemption is for rounds that broke nothing at all.

    Empty `node_ids` is never external. pytest failed and the summary could not
    be parsed, which is a reason to know less, not a reason to grant an
    exemption — this whole path fails closed.
    """
    new = [n for n in node_ids if n not in base_failed]
    return (bool(node_ids) and not new), new


def _name_ids(ids: list[str], cap: int = 20) -> str:
    """Failing node ids for a rung detail: every one up to `cap`, then a count.
    Whole ids only — a clipped id reads as the name of a test that does not
    exist."""
    shown = ", ".join(ids[:cap])
    return shown + (f", +{len(ids) - cap} more (all in data.failed_node_ids)"
                    if len(ids) > cap else "")


# A list this long is a fact about `data`, not a fact about the verdict.
_DETAIL_LIST_MAX_IN_PROSE = 6


def _detail_counts(counts: dict) -> dict:
    """The suite counts as they may be interpolated into a rung DETAIL (#2726).

    A list value too long to read in a sentence is replaced by its length and the
    place the ids really are; the rung's own `data` keeps every one whole. The
    rule is about the size of a value, not the name of a key, because `counts` is
    an open set — `parallel_only_failures`, `serial_retry_files`,
    `parallel_failures`, `pin_findings` and whatever the parser grows next all
    arrive at the same interpolation, and an allowlist of which keys are allowed
    to be bulky is a guard that fails the first time someone adds one.

    Round SM_20261014_233144 is why: interpolating `counts` verbatim put 9544
    characters of load flakes in front of the sentence that named the two tests
    the round actually broke, and the 2000-char cap (`DETAIL_MAX_CHARS`) cut the
    sentence off. The stored verdict then named eight flaky nodes and no blamed
    one — the opposite of its own conclusion.

    Never mutates `counts`: the rung's data is built from that same dict.
    """
    out = {}
    for key, val in (counts or {}).items():
        if isinstance(val, (list, tuple, dict)) and len(val) > _DETAIL_LIST_MAX_IN_PROSE:
            out[key] = f"<{len(val)} entries — whole list in this rung's data>"
        else:
            out[key] = val
    return out


# How many times a candidate failure that the base probe did NOT reproduce is
# re-run before it is called the round's own. Three, so a node that fails every
# repeat has been asked four times in total counting the suite run — enough to
# separate "this change broke it" from "this run flickered", and seconds of
# wall clock for the handful of node ids a round typically fails.
REPEAT_RUNS = 3
# Above this many new failures the tree is broken, not fickle, and the repeats
# would only spend minutes proving what `failed` already says.
REPEAT_MAX_NODES = 40
REPEAT_TIMEOUT = 300.0


def _reconfirm_candidate_failures(python: Path, root: Path,
                                  node_ids: list[str], *,
                                  repeats: int = REPEAT_RUNS,
                                  timeout: float = REPEAT_TIMEOUT,
                                  env: dict | None = None) -> tuple[list[str], str]:
    """`(flaky_ids, note)` — the nodes among `node_ids` that pass a repeat run.

    The `tests` rung used to decide "pre-existing vs new in this round" from one
    pytest invocation on each side: one candidate run, one base probe of the
    failing files. A node that flickers therefore belonged to whichever round
    happened to trip it, and because `backlog.implemented_ids` counts any
    finished round as the item's one attempt, the item was spent by a coin toss.
    Round SM_20260916_042752 was refused for `all 1 failure(s) are new in this
    round` on a node that failed 1 run in 5 at the base it branched from, where
    the base probe's single run came back green.

    So a node that was not reproduced at base is asked again, up to `repeats`
    times. One pass and it is flaky — an intermittent red is a fact about the
    box or about test order, not about this diff. Failing every repeat keeps the
    old verdict verbatim.

    Called only with the nodes the base probe did NOT already reproduce, and
    only by node id: a node whose file the base probe already runs is attributed
    by that probe, and re-running whole files here would spend the suite a
    second time to learn nothing new.

    Fails closed the same way the base probe does. `pytest rc == 0` is a pass,
    and `pytest rc != 0 with the node absent from the summary` is a pass only
    when pytest actually ran — a missing interpreter, a usage error or a crash
    all come back naming nothing, and granting flaky on those would hand every
    environment break an exemption. No exception escapes: an attribution that
    cannot be earned is the round's, which is the status quo.
    """
    k = int(repeats)
    if k <= 0:
        return [], f"repeats off (k={k}); attribution from one run"
    if not node_ids:
        return [], "no node ids to re-run"
    if len(node_ids) > REPEAT_MAX_NODES:
        return [], (f"{len(node_ids)} new failures (>{REPEAT_MAX_NODES}) is a broken "
                    "tree, not a flake: repeats skipped")
    flaky: list[str] = []
    pending = list(node_ids)
    try:
        for _ in range(k):
            if not pending:
                break
            r = _run([str(python), "-m", "pytest", "-q", "--no-header",
                      "-p", "no:cacheprovider", "-m", TESTS_MARK_EXPR, *pending],
                     cwd=root, env=env or None, timeout=timeout)
            text = r.stdout + r.stderr
            if not _parse_pytest_summary(text)["collected"]:
                tail = " | ".join(text.strip().splitlines()[-3:])[:200]
                return flaky, (f"reconfirm INCONCLUSIVE after {len(flaky)} flaky — "
                               f"pytest produced no summary (rc={r.returncode}): {tail}")
            named = set(_failed_node_ids(text))
            # A node "passed" only if the run named neither the node nor its
            # file: a collection failure comes back as `ERROR tests/x.py`, which
            # names the file and means nothing inside it ran.
            passed = [n for n in pending
                      if n not in named and n.split("::", 1)[0] not in named]
            flaky.extend(passed)
            # Anything that did not clearly pass stays in the batch — including a
            # node the run never named because its file failed to collect, which
            # is neither a pass nor a named failure.
            pending = [n for n in pending if n not in passed]
    except subprocess.TimeoutExpired:
        return flaky, (f"reconfirm timed out after {timeout:.0f}s with "
                       f"{len(pending)} node(s) still failing")
    except Exception as exc:
        return flaky, f"reconfirm failed: {type(exc).__name__}: {exc}"
    if not pending:
        return flaky, (f"{len(flaky)} failure(s) passed a repeat run of {k} and are "
                       f"recorded as flaky")
    return flaky, (f"{len(flaky)} of {len(node_ids)} passed a repeat run; "
                   f"{len(pending)} failed all {k}")


#: pytest's own "this id does not exist in this checkout" line, matched on the
#: FULL run text — the probe's note keeps only the last lines of the run, and
#: these are not there. An id pytest names was resolved against the tree it ran
#: in and found absent, which is the one question a by-FILE probe cannot answer
#: either (item #5254).
_MISSING_NODE_RE = re.compile(r"^ERROR: not found: (\S+)", re.M)


def _failures_at_base(python: Path, live_root: Path, base: str,
                      node_ids: list[str], scratch: Path,
                      env: dict | None = None, *, by_node: bool = False,
                      missing_file: str = "unresolved",
                      timeout: float | None = None,
                      excerpt_path: Path | None = None) -> tuple[set[str], str]:
    """Which of `node_ids` already fail at `base`, in a throwaway worktree.

    Module-level and fully parameterised so it can be exercised against a real
    throwaway repo without standing up a Gate.

    Fails closed in every direction: a worktree that will not create, a probe
    that times out, a python that will not start — all return the empty set,
    which classifies the failure as the round's own. The cost of being wrong
    that way is the status quo; the cost of being wrong the other way is
    landing a change nobody checked.

    The worktree is at base; the data root has to be too. `env` arrives as the
    tests rung's own (`_child_env` with the round home), whose `LLOYD_DATA` is
    the round data root the failing run just wrote into, so a store or cache
    the CANDIDATE's tests created was present "at base" and its own defect
    reproduced there — `external_blocker`, the item excused, the real cause
    never reported (#1436: a 0-row `kg.sqlite` provisioned by the round's own
    test). The probe therefore swaps in a data root of its own under `scratch`,
    fresh per probe and removed with the worktree. `HOME` stays the round's:
    the round home is a symlink farm over the real one, so the only residue it
    can hold is `lloyd-data`, and that is the directory being replaced.

    `by_node` aims pytest at the exact node ids instead of their files, which is
    what the implement-pickup probe needs: its question is "does THIS item's own
    node still fail", and a sibling failure in the same file is the file's
    answer, not the item's. The default stays by-file — the exit-4 hazard below
    is what makes the base probe safe. And at pickup a node that has vanished
    since the item was filed is exactly the case that must NOT read as healed,
    so `by_node` additionally answers "nothing passed and nothing failed" as
    inconclusive rather than as a clean run, which is what catches that case.

    `missing_file` says what a node whose FILE is absent at base counts as, and
    only applies with `by_node`, because by-file already skips such a node.
    The default `unresolved` is the pickup reading just described: the node joins
    the reported failures, since a node that has gone since its item was filed
    has not been healed. `omit` is the `tests` rung's reading of a node in a file
    this round's diff touched (#4649): a file the round ADDED cannot carry a
    failure that predates the round, so the node is left out of the pytest
    invocation AND out of the returned set — it stays the round's by
    construction — and the note counts them, so a reader of `gate.json` can see
    that the question was never asked of those nodes rather than that it was
    asked and answered "green".
    """
    if not node_ids:
        return set(), "no node ids to probe"
    wt = scratch / "baseline"
    shutil.rmtree(wt, ignore_errors=True)
    probe_data = scratch / "baseline-data"
    shutil.rmtree(probe_data, ignore_errors=True)
    r = W.git(live_root, "worktree", "add", "--detach", "-q", str(wt), base)
    if r.returncode != 0:
        return set(), f"baseline worktree failed: {r.stderr.strip()[:200]}"
    try:
        # Probe by FILE, never by node id. Handed a node id that does not exist
        # at the base — a test the round itself added — pytest exits 4 with
        # `ERROR: not found:` and runs *nothing*, so one new test would hide
        # every pre-existing failure beside it and the probe would report a red
        # tree as green. Files the round added are skipped for the same reason
        # and are new by construction.
        # `targets` is the file list, or with `by_node` the node ids whose FILE
        # exists — the existence check is always by file, because `wt/x.py::t` is
        # not a path and every node id names the file it lives in.
        files = []
        vanished = []
        omitted: list[str] = []
        for nid in node_ids:
            f = nid.split("::", 1)[0]
            t = nid if by_node else f
            if not (wt / f).exists():
                if by_node:
                    # At pickup the file cannot simply be skipped: pytest is
                    # never told about it, its own green run would answer for a
                    # node that no longer exists, and the item would be closed as
                    # healed with its test deleted. It is a node that did not pass.
                    # Under `omit` (#4649) the same node is instead left out of
                    # both the run and the answer: its file came into existence
                    # with this round, so no failure in it can predate the round.
                    (omitted if missing_file == "omit" else vanished).append(nid)
                continue
            if t not in files:
                files.append(t)
        if not files:
            if omitted:
                # Nothing to hand pytest, and that IS the answer: every node
                # asked lives in a file the round added. It starts with "probed "
                # for the same reason the run below does — `_probe_conclusive`
                # reads the note, and a non-answer must not be mistaken for this
                # one. An empty `failed` here charges each node to the round.
                return set(), (f"probed 0 node(s) at base {base[:8]}: 0 already failing "
                               f"(+{len(omitted)} whose file is absent at base)")
            return set(), ("none of the failing files exist at base" if not by_node
                           else f"none of the probed nodes exist at base {base[:8]}")
        probe_env = dict(env or {})
        if probe_env:
            probe_env["PYTHONPATH"] = str(wt)
        if "LLOYD_DATA" in probe_env:
            probe_data.mkdir(parents=True, exist_ok=True)
            probe_env["LLOYD_DATA"] = str(probe_data)
        # `--no-header -p no:cacheprovider`: the probe must not write a
        # .pytest_cache into a tree it is about to delete, and must not read
        # one written by the candidate run.
        to = float(timeout) if timeout else EXTERNAL_PROBE_TIMEOUT
        r = _run([str(python), "-m", "pytest", "-q", "--no-header",
                  "-p", "no:cacheprovider", "--continue-on-collection-errors",
                  "-m", TESTS_MARK_EXPR, *files],
                 cwd=wt, env=probe_env or None, timeout=to)
        text = r.stdout + r.stderr
        summ = _parse_pytest_summary(text)
        failed = set(_failed_node_ids(text))
        # Every node id this run named and could not resolve — pytest's own
        # `ERROR: not found:` line, matched on the FULL text. A note keeps only the
        # last lines of a run, and on exit 4 (when pytest runs NOTHING) those are
        # exactly the lines that scroll off, so an aborted batch would otherwise
        # report that it aborted and leave the caller no way to ask WHICH node it
        # aborted on. That list is what the caller needs: the file of a node pytest
        # could not find is the one file whose by-FILE re-run can still answer for
        # it (#5254 clause 1).
        unresolved = list(dict.fromkeys(_MISSING_NODE_RE.findall(text)))
        # pytest writes its own miss with an ABSOLUTE path (measured in a base
        # checkout: `ERROR: not found: /tmp/…/baseline/tests/test_pre.py::test_x`),
        # while the batch, the note and the rung's `asked` list are all relative to
        # the tree. Stripped to one spelling here, or the rung matching these ids
        # against what it asked would match none of them and re-probe nothing —
        # silently losing the recovery this whole path exists to run.
        wt_prefix = f"{wt}/"
        unresolved = [u[len(wt_prefix):] if u.startswith(wt_prefix) else u
                      for u in unresolved]
        # "pytest ran and found nothing pre-existing" and "pytest never ran"
        # both come back as an empty set, and only one of them is an answer.
        # A missing interpreter, a broken venv or a usage error all exit
        # non-zero with no summary — and reporting that as "0 already failing"
        # blames the round for breakage it may not own, silently, which is the
        # failure this whole probe exists to stop. Same verdict either way
        # (no exemption), but the note has to say which one happened.
        if not failed and not summ["collected"]:
            tail = " | ".join(text.strip().splitlines()[-3:])[:200]
            return set(), _note_unresolved(
                f"baseline probe INCONCLUSIVE at base {base[:8]} — "
                f"pytest produced no summary (rc={r.returncode}): {tail}", unresolved)
        if by_node and vanished:
            # A node whose FILE is gone was never handed to pytest, so this run
            # cannot speak for it and the summary cannot be allowed to: it is not
            # green at this head, which is what `unresolved` asks.
            failed |= set(vanished)
        if by_node and not failed and not summ["passed"]:
            # Selected nothing: a node renamed since the item was filed, every
            # target deselected by `TESTS_MARK_EXPR`, or a whole run of xfails.
            # An empty `failed` here is pytest agreeing to a question it was never
            # asked, and at pickup that reading closes a live item as healed.
            tail = " | ".join(text.strip().splitlines()[-3:])[:200]
            return set(), _note_unresolved(
                f"head probe INCONCLUSIVE at base {base[:8]} — nothing "
                f"passed and nothing failed (rc={r.returncode}): {tail}", unresolved)
        # The bodies of what this run reproduced, written OUTSIDE `scratch`:
        # `wt` and `probe_data` are both deleted in the `finally` below, so a body
        # written under them dies with the attribution it was meant to support and
        # the only witness to "this failure predates your diff" is a count again
        # (item 2876). Keyed on the ids this run itself named, not on `failed`:
        # `by_node` adds nodes whose file is gone, which this run never executed,
        # and a body for a test pytest did not run is a body nobody wrote. On the
        # answering path only — an INCONCLUSIVE run returned above, reproducing
        # nothing, and an empty body store beside "pytest never ran" is a phantom.
        if excerpt_path is not None:
            write_failure_excerpts(excerpt_path, text, _failed_node_ids(text),
                                   source=f"base probe at {base[:8]}"
                                          f"{'' if not by_node else ' (by node)'}")
        where = " in a fresh data root" if "LLOYD_DATA" in probe_env else ""
        lost = (f" (+{len(vanished)} whose file is gone)" if by_node and vanished else "")
        # Counted, never listed one by one: these are nodes the run was not told
        # about at all, and a note that reads "0 already failing" beside them
        # would be the silent-wrong-answer this probe's whole design refuses.
        skipped = f" (+{len(omitted)} whose file is absent at base)" if omitted else ""
        return failed, (f"probed {len(files)} {'node' if by_node else 'file'}(s) "
                        f"at base {base[:8]}{where}: {len(failed)} already failing"
                        f"{lost}{skipped}")
    except subprocess.TimeoutExpired:
        return set(), (f"baseline probe timed out after "
                       f"{(float(timeout) if timeout else EXTERNAL_PROBE_TIMEOUT):.0f}s")
    except Exception as exc:
        return set(), f"baseline probe failed: {type(exc).__name__}: {exc}"
    finally:
        W.git(live_root, "worktree", "remove", "--force", str(wt))
        W.git(live_root, "worktree", "prune")
        shutil.rmtree(wt, ignore_errors=True)
        shutil.rmtree(probe_data, ignore_errors=True)


#: The label `_note_unresolved` writes and `_unresolved_from_note` reads back. One
#: constant for both sides, so a probe cannot rename its own evidence out of the
#: caller's reach (the #4171 one-writer-one-reader rule).
UNRESOLVED_NOTE_LABEL = "node id(s) unresolved at base:"


def _note_unresolved(note: str, ids) -> str:
    """Append to an inconclusive probe's note the node ids that run could not
    resolve, so `gate.json` — the only place a later reader looks to ask why a rung
    was inconclusive — names them instead of leaving a count with nothing to ask
    about. The caller reads them back out with `_unresolved_from_note`, which is
    the only way a by-node leg can find out WHICH file to re-probe whole when its
    batch aborted before its stdout said so (#5254 clause 1)."""
    seen = list(dict.fromkeys(ids or ()))
    if not seen:
        return note
    return f"{note} | {len(seen)} {UNRESOLVED_NOTE_LABEL} {', '.join(seen)}"


def _unresolved_from_note(note: str) -> list[str]:
    """The node ids an inconclusive probe's note names, in the order it named them.

    Two labels put ids into a note — `_note_unresolved`'s count, and pytest's own
    `ERROR: not found:` line, which is quoted into a note assembled from the run's
    last lines — so reading one of them alone would re-probe some of the files a
    leg degraded and none of the others. Not anchored to a line start the way the
    probe's own counting is: a note joins the run's lines with ` | ` (item #5254
    clause 2). An empty list means the note named nothing, which for a timed-out
    leg is the truth — it reached no node at all."""
    text = str(note or "")
    ids = list(dict.fromkeys(re.findall(r"ERROR: not found: (\S+)", text)))
    idx = text.rfind(UNRESOLVED_NOTE_LABEL)
    if idx >= 0:
        ids += [t.strip() for t in text[idx:].split(":", 1)[1].split(",") if t.strip()]
    return list(dict.fromkeys(ids))


def _probe_conclusive(note: str) -> bool:
    """Whether `_failures_at_base` actually answered. Every non-answer — a
    worktree that would not create, a timeout, a crash, a pytest that produced
    no summary — returns an empty set too, and only its note tells them apart.
    A non-answer grants nothing (the `tests` rung fails closed on it) and is
    never written into the red set."""
    n = str(note or "")
    return n.startswith("probed ") or n == "none of the failing files exist at base"


#: How long the implement-pickup probe waits for its one pytest run before it
#: calls the answer inconclusive. The run holds only the item's own nodes —
#: #2384's re-triage answered the same question in 1.73 s — so this is a guard
#: against a hang, not an expected duration, and it is half the gate's own
#: `EXTERNAL_PROBE_TIMEOUT` because it runs on the implement loop's slot: a hung
#: probe idles the pool that much longer before the status quo resumes.
PICKUP_PROBE_TIMEOUT = 300.0


def _pickup_scratch() -> Path:
    """A throwaway scratch dir for one pickup probe, on disk beside the rounds.

    Not `/tmp`: this box's `/tmp` is a 1M-inode tmpfs the suite has filled twice
    (2026-09-22, 2026-09-29), and the probe writes a whole checkout into it.
    """
    W.WORK_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="red-tree-pickup-", dir=str(W.WORK_ROOT)))


def _pickup_env(scratch: Path) -> dict:
    """The environment for one pickup probe: the real `HOME`, and nothing else a
    test could write into.

    The same guards `Gate._child_env` exists for — a test that forgot its
    isolation fixture must not be able to write a `BROKEN` flag into the live
    self-mod state dir or append to the production audit trail from a probe that
    is supposed to be read-only judgment. `LLOYD_DATA` is set so that
    `_failures_at_base` swaps in its own fresh data root under `scratch` (the
    #1436 rule); `HOME` stays real because there is no round home to point at,
    and the residue a hand-full of tests can leave in a real home is smaller
    than the wrong verdict a broken symlink farm would produce. No `TMPDIR`: the
    short-socket-path scheme (`_child_tmpdir`) is owned by a round id, and a
    pickup scratch is not one.
    """
    state = scratch / "state"
    (state / "automod").mkdir(parents=True, exist_ok=True)
    (state / "guardian").mkdir(parents=True, exist_ok=True)
    (scratch / "data").mkdir(parents=True, exist_ok=True)
    return {
        "PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
        "LLOYD_AUTOMOD_STATE": str(state / "automod"),
        "LLOYD_GUARDIAN_STATE": str(state / "guardian"),
        "LLOYD_VOICE_ALERTS": "0",
        "LLOYD_DATA": str(scratch / "data"),
    }


def _reported_red(node: str, named: set[str]) -> bool:
    """Did pytest report this node — or the test this node names — as failing?

    Three shapes, in the order the summary can actually show them. The exact id,
    which is the ordinary case. Then its FILE: a collection error is reported as
    `ERROR path/test_x.py`, naming the file and meaning nothing inside it ran, and
    the by-FILE base probe reports files for the same reason — a node whose file
    is in the set has not been seen to pass. Then a parametrization that moved: an
    item filed against `test_beta` whose test HEAD fails as `test_beta[1]` and
    `test_beta[2]`, which is what the short summary prints, so exact-id membership
    alone would close the item while its own red sits in the output two lines up.
    That comparison is whole-string on `file::name` with the bracket suffix
    dropped, so `test_a` never matches someone else's `test_ab[1]`.
    """
    if node in named:
        return True
    if node.split("::", 1)[0] in named:
        return True
    base = node.split("[", 1)[0]
    return "::" in node and any(other.split("[", 1)[0] == base for other in named)


def red_tree_state_at_head(node_ids, *, python: Path | None = None,
                           live_root: Path | None = None,
                           scratch: Path | None = None,
                           timeout: float = PICKUP_PROBE_TIMEOUT) -> dict:
    """Do these nodes still fail at the live tree's HEAD? One throwaway worktree, one pytest.

    The `tests` rung's question is "did the ROUND break this"; this is the
    implement loop's question — "is the red this item filed still there" — and
    it is the same probe with the base pointed at HEAD and the targets at the
    item's own node ids (`by_node`), so it inherits the worktree, the fresh data
    root and the fail-closed shape rather than copying them.

    Returns `{"head", "probed", "unresolved", "conclusive", "note"}`.
    `unresolved` holds every node the run did not clearly pass — the node, or its
    file, named in the summary — which is the same rule `_reconfirm_candidate_
    failures` uses for "passed": a collection error comes back as `ERROR x.py`,
    naming the file and meaning nothing inside it ran, and at pickup that is a
    node still red, never a heal. `conclusive` is `_probe_conclusive` on the
    probe's own note, never on its empty set: a worktree that would not build, a
    timeout and a pytest that collected nothing ALL answer "no failures", and
    only the note tells them from a run that found none (#2385's polarity trap —
    at pickup the empty set means CLOSE, which is the opposite of what it means
    at the gate). While `conclusive` is False, `unresolved` is every node asked:
    the two fields never disagree about what a caller may conclude.
    """
    nodes = list(dict.fromkeys(str(n).strip() for n in (node_ids or ()) if str(n).strip()))
    live = Path(live_root) if live_root else LIVE_ROOT
    try:
        head = W.head(live) or ""
    except Exception:  # noqa: BLE001 — a tree git cannot name is not a tree to close against
        head = ""
    if not nodes:
        return {"head": head, "probed": [], "unresolved": [], "conclusive": False,
                "note": "no nodes to probe"}
    if not head:
        return {"head": "", "probed": nodes, "unresolved": list(nodes),
                "conclusive": False, "note": "the live tree's HEAD could not be read"}
    if python is None:
        from scripts.automod.round import live_venv_python
        python = live_venv_python(live)
    mine = scratch is None
    sc = Path(scratch) if scratch else None
    try:
        sc = sc or _pickup_scratch()
        failed, note = _failures_at_base(Path(python), live, head, nodes, sc,
                                         _pickup_env(sc), by_node=True, timeout=timeout)
        conclusive = _probe_conclusive(note)
        named = set(failed)
        # No answer is the still-red answer. `_failures_at_base` fails CLOSED, so
        # on a worktree that would not build, or a pytest that hung or collected
        # nothing, `failed` is empty for reasons to do with the probe and none to
        # do with the nodes; leaving `unresolved` empty there would hand a caller
        # that forgot to read `conclusive` a list that says "everything passed".
        unresolved = (list(nodes) if not conclusive
                      else [n for n in nodes if _reported_red(n, named)])
        return {"head": head, "probed": nodes, "unresolved": unresolved,
                "conclusive": conclusive, "note": note}
    except Exception as exc:  # noqa: BLE001 — no answer is never a reason to close an item
        return {"head": head, "probed": nodes, "unresolved": list(nodes),
                "conclusive": False, "note": f"pickup probe failed: {type(exc).__name__}: {exc}"}
    finally:
        if mine and sc is not None:
            shutil.rmtree(sc, ignore_errors=True)


# How long a per-base red set (`state.read_red_set`) stands in for the base
# probe. `automod.gate.red_set_max_age_s` overrides it.
RED_SET_MAX_AGE_S = 6 * 3600


def _gate_cfg(key: str, default):
    """`automod.gate.<key>` from config, or the default. Never raises."""
    try:
        from app.config import CONFIG
        return ((CONFIG.get("automod") or {}).get("gate") or {}).get(key, default)
    except Exception:
        return default


class _ReviewPrefetch:
    """One grading turn started beside the tests rung (`Gate._start_review_prefetch`).

    The snapshot it graded is owned here until the rung joins it (the rung's
    post step drops it) or the gate throws it away (`abandon`). The lock
    closes the one race that matters: a thread still creating its checkout
    when the gate gives up must drop that checkout itself, or it leaks.
    """

    def __init__(self, key: dict):
        self.key = key
        self.done = threading.Event()
        self.bundle: dict | None = None
        self.error: BaseException | None = None
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._abandoned = False
        self._snapshot: Path | None = None
        self._session_id = ""

    def adopt_snapshot(self, snap: Path | None) -> bool:
        """False when the gate already gave up: the caller drops `snap`."""
        with self._lock:
            if self._abandoned:
                return False
            self._snapshot = snap
            return True

    def set_session(self, session_id: str) -> None:
        with self._lock:
            self._session_id = session_id
            late = self._abandoned
        if late:
            Gate._cancel_grader(session_id)

    def abandon(self) -> tuple[Path | None, str]:
        """Mark it thrown away; hand back the snapshot to drop and the session."""
        with self._lock:
            self._abandoned = True
            snap, self._snapshot = self._snapshot, None
            return snap, self._session_id


# --------------------------------------------------------------------------- #
# The derived skip ceiling (#3143). Read the ledger, derive the rail.
# --------------------------------------------------------------------------- #

def _green_full_tests_data(path: Path) -> dict | None:
    """One round's `gate.json` `tests` rung as a base row, or None if it is not one.

    A row has to be GREEN (`ok` true on the rung's own verdict) and FULL: the
    detail must not begin `REUSED` — a re-gate's carried-over verdict, which
    reports some earlier run's counts under this round's name — and `data` must
    carry no `partial` key. That last filter is not hygiene, it is the difference
    between a base and a lie: the partial branch of `_tests_pass` runs only the
    changed test files, so its `tests_skipped` is one file's skips in a field the
    whole-suite rail reads. `SM_20261021_222704` reports `tests_skipped: 0` that
    way while its detail says `15 passed, 0 skipped`; one such row in a sample of
    five is enough to pull a base of 39 down to 31, which tightens the rail on the
    very rounds it exists to protect.

    Anything unreadable is a None, deliberately. A corrupt, half-written or absent
    report is a ledger with no row in it, and the answer to "no rows" is the floor;
    a probe that raised would take the ladder down over a file the retention sweep
    is allowed to leave behind.
    """
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    for rung in report.get("rungs") or []:
        if not isinstance(rung, dict) or rung.get("name") != "tests":
            continue
        if not rung.get("ok"):
            return None
        if str(rung.get("detail") or "").startswith("REUSED"):
            return None
        data = rung.get("data")
        if not isinstance(data, dict) or "partial" in data:
            return None
        return data
    return None


def _skip_base_median(exclude_round: str | None = None) -> int | None:
    """The median `tests_skipped` of the newest green full runs, or None.

    Walks `state.ROUNDS_DIR` newest-first and stops at `PYTEST_SKIP_BASE_SAMPLES`
    rows, having read at most `PYTEST_SKIP_BASE_SCAN_CAP` directories. The store is
    read as a module attribute of `scripts.automod.state`, the way
    `base_probe_excerpts_path` reads it, so a test moves the ledger by moving
    `ROUNDS_DIR` and this has no idea it was moved.

    Newest-first by directory NAME, not mtime: the round id is its own UTC
    timestamp (`SM_%Y%m%d_%H%M%S`), so a name sort is one pass over `iterdir()`
    where an mtime sort is a `stat()` per directory — on the 1994 directories the
    store held on 2026-10-22, in the gate's own hot path, that is the entire cost
    of the probe. `exclude_round` drops the round being gated: on a re-gate its own
    previous report is sitting there, and a round must not grade its own skip count
    into the baseline that decides whether it is allowed to skip.

    The median is `int()`-cast because the ceiling is a count, and the median of an
    even sample (fewer rows than the sample size, which is what a young or thinned
    ledger gives) is the mean of two middle values. Truncating is the one direction
    that cannot widen the rail on a thin sample.
    """
    rounds_dir = S.ROUNDS_DIR
    if not rounds_dir.is_dir():
        return None
    try:
        dirs = sorted((d for d in rounds_dir.iterdir() if d.is_dir()),
                      key=lambda d: d.name, reverse=True)
    except OSError:
        return None
    rows: list[int] = []
    for d in dirs[:max(0, int(PYTEST_SKIP_BASE_SCAN_CAP))]:
        if exclude_round and d.name == exclude_round:
            continue
        data = _green_full_tests_data(d / "gate.json")
        if data is None:
            continue
        value = data.get("tests_skipped")
        if isinstance(value, int) and not isinstance(value, bool):
            rows.append(value)
            if len(rows) >= max(1, int(PYTEST_SKIP_BASE_SAMPLES)):
                break
    if not rows:
        return None
    return int(statistics.median(rows))


#: How many node ids of one run's predating-loss set ride onto that round's report.
#: The differential rule in `_predating_ruling` compares ids, so this is the whole
#: bound on how far back that comparison can see: above it the set is marked
#: truncated and the next round falls back to the count rail rather than believing
#: a partial set (the same shape as `EVENT_ID_CAP`, which bounds the ledger row;
#: this bounds `gate.json`, which is where the comparison actually reads from).
PREDATING_LOSS_NODE_CAP = 400

#: How wide the two lists the LOSS FLOOR is built from are published on the durable
#: event (`predating_unexercised_nodes`, `predating_absent_files`). Wider than
#: `PREDATING_LOSS_NODE_CAP` on purpose, and named apart because the two lists are read
#: for different things: the loss list is prose for a reviewer, while the floor's subset
#: test is only as good as the set it was seeded from, and `predating.loss_set_of`
#: refuses a truncated one. At 400 the seeded floor would have been unusable on a suite
#: carrying more than 400 predating skips -- which is a floor that simply never exists,
#: and a rule that cannot fire is worse than one that fires wrongly, because it is
#: invisible. `predating_floor_publish` overrides it for a test or a ruling.
PREDATING_FLOOR_NODE_PUBLISH = 1500


def _predating_baseline(exclude_round: str | None = None) -> dict:
    """What the newest green FULL run left on record about its predating suite.

    The differential the lineage rule needs: not "did any predating node fail to
    run", which the tree itself answers wrong (the suite of 2026-11-24 holds ~40
    skips and 3 xfails in files no round is touching — which is what
    `PYTEST_MAX_SKIPPED` and its headroom exist for), but "did any predating node
    stop running that was running when the last round landed". Same posture as the
    base probe: a break this round did not make is not this round's.

    Reads the newest green full `tests` rows out of `state.ROUNDS_DIR` exactly the
    way `_skip_base_median` does — newest by directory NAME, which is the round's
    own UTC timestamp, so no `stat()` per directory; `exclude_round` drops the round
    being gated so it cannot grade itself into its own baseline — and returns the
    newest row that carries a predating block at all.

    ``{"unexercised": set[str] | None, "absent_files": set[str] | None,
       "round": str | None, "rows": int, "truncated": bool}``

    A `None` set means that row recorded no such list, which is the state of every
    report written before #4548 landed: no baseline, so the differential cannot be
    applied and the caller says so and falls back to a count rail instead of
    applying a stricter rule than the evidence supports. `truncated` is the row's own
    admission that its id list was capped, which makes its set unusable as a
    subtraction for the ids that did not fit.

    Read from `state/rounds/<round>/gate.json`, not from the worktree: those files
    outlive landing, which is the only reason a differential against "the last time
    the suite ran whole" is implementable at all.
    """
    out: dict = {"unexercised": None, "absent_files": None, "round": None,
                 "rows": 0, "truncated": False,
                 # #4711: the holes the baseline round could not report because its own
                 # diff quarantined them. `quarantine_unexercised`/`quarantine_absent`
                 # are the precise lists a post-#4711 row publishes; `quarantine_files`
                 # is the file-granular fallback for a legacy row, and `quarantine_precise`
                 # says which of the two this is. See the branch that fills them.
                 "quarantine_unexercised": set(), "quarantine_absent": set(),
                 "quarantine_files": set(), "quarantine_precise": True,
                 "quarantine_truncated": False}
    rounds_dir = S.ROUNDS_DIR
    if not rounds_dir.is_dir():
        return out
    try:
        dirs = sorted((d for d in rounds_dir.iterdir() if d.is_dir()),
                      key=lambda d: d.name, reverse=True)
    except OSError:
        return out
    promoted: set[str] | None = None
    for d in dirs[:max(0, int(PYTEST_SKIP_BASE_SCAN_CAP))]:
        if exclude_round and d.name == exclude_round:
            continue
        data = _green_full_tests_data(d / "gate.json")
        if data is None:
            continue
        out["rows"] += 1
        if data.get("predating_status") not in (PR.CLEAN, PR.LOSSES):
            continue                      # unevaluated is not a baseline
        # `predating_unexercised_nodes` is the differential's counterpart: the ids
        # that were NOT run. `predating_loss_nodes` would also name nodes that ran and
        # FAILED, and a failure is a different question with a different owner — the
        # base probe, which is what decides whether a red node is this round's. A row
        # from before #4548 has neither key, and that is the "no baseline" state, not
        # a state of "nothing was unexercised".
        unex = data.get("predating_unexercised_nodes")
        absent = data.get("predating_absent_files")
        if not isinstance(unex, list) and not isinstance(absent, list):
            continue                        # a pre-#4548 row: no block here
        # Only a round that LANDED is a baseline (finding 11): a never-landed round's
        # green run describes a tree `main` never had, and its quarantined skips would
        # excuse the next round's. `promoted` read lazily, once per call.
        if promoted is None:
            promoted = _promoted_round_ids()
        if d.name not in promoted:
            out["skipped_unlanded"] = int(out.get("skipped_unlanded") or 0) + 1
            continue
        out["round"] = d.name
        out["truncated"] = bool(data.get("predating_unexercised_truncated"))
        out["unexercised"] = set(str(x) for x in unex) if isinstance(unex, list) else None
        out["absent_files"] = (set(str(x) for x in absent)
                               if isinstance(absent, list) else None)
        # The holes this baseline could NOT report, because its own diff quarantined them
        # (#4711). A quarantined node that SKIPPED reaches neither `unexercised_nodes`
        # (the lineage loop sets quarantined files aside before that list is built) nor
        # `loss_files` (which needs a node to carry it), so a baseline that edited a file
        # carrying a permanent skip publishes a hole list that is missing exactly the
        # holes its edit hid — and the next round, which edited nothing, is refused for
        # them as "newly forbidden". SM_20261129_164309 did precisely that to
        # tests/test_eval_ceiling_fields.py and held four `LLOYD_CI` skips in its
        # 172-node quarantine, and every round based on it since has been refused there.
        hidden, hidden_files = (data.get("predating_quarantined_unexercised_nodes"),
                                data.get("predating_quarantined_absent_files"))
        if isinstance(hidden, list) and isinstance(hidden_files, list):
            out["quarantine_unexercised"] = {str(x) for x in hidden}
            out["quarantine_absent"] = {str(x) for x in hidden_files}
            out["quarantine_truncated"] = bool(
                data.get("predating_quarantined_unexercised_truncated")
                or data.get("predating_quarantined_absent_truncated"))
        else:
            # A baseline written before #4711 recorded its quarantine as a COUNT and
            # nothing else — SM_20261129_164309's row says `quarantined_nodes: 172` and
            # names none of them — so what that quarantine hid cannot be listed. One thing
            # its report does carry is the round's own diff, and a node whose file that
            # round edited is by construction a node it never graded as predating evidence:
            # file granularity is all that is recoverable, and it is the granularity the
            # quarantine itself works at. The arm is therefore COARSER than the rule it
            # stands in for — it excuses a node that ran green in that baseline too, for
            # the whole life of that baseline — which is the price of unblocking the rounds
            # a hidden skip is holding, and no wider than the blind spot it compensates
            # for. A path that is not a test file never matches a node's file part. The
            # arm retires on its own: the first green FULL round gated after this landed
            # publishes the precise lists, and from then on the branch above is what runs.
            out["quarantine_files"] = _report_changed_paths(d / "gate.json")
            out["quarantine_precise"] = False
        return out
    return out


def _report_changed_paths(path: Path) -> set[str]:
    """The paths one round's own `gate.json` says it changed, or the empty set.

    Read from the report document and not the rung's data, because `changed_paths` is a
    head-level fact (#4711's legacy quarantine arm). Anything unreadable is the empty
    set, for the reason `_green_full_tests_data` gives: an absent report is a ledger with
    no row in it, and the answer to that is the differential alone.
    """
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    paths = report.get("changed_paths") if isinstance(report, dict) else None
    return {str(p) for p in paths} if isinstance(paths, list) else set()


#: How far back from the end of `promotions.jsonl` the floor is reconciled. The store is
#: ~23 MB and must never be ordered whole (the item's own instruction, and the shape the
#: owed audit is bounded the same way), so the floor is rebuilt from the tail that
#: covers the rounds since it was last written, and a floor older than that window is
#: simply kept as recorded rather than silently rebuilt from a partial history.
PREDATING_FLOOR_SCAN_BYTES = 4_000_000


def _predating_ledger_tail(path=None, cap: int | None = None):
    """Parsed rows from the last `cap` bytes of the ledger, oldest first, torn tail kept.

    The final line is kept even when the read window cuts it: the durable `rung=tests`
    row that seeded or advanced the floor is normally the newest thing in the store, and
    a torn row fails `json.loads` and drops out, so this cannot invent a landing — and
    one fewer parse means the floor is not advanced, which is the direction that stays
    safe.
    """
    path = S.LEDGER_PATH if path is None else Path(path)
    cap = PREDATING_FLOOR_SCAN_BYTES if cap is None else int(cap)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > cap:
                fh.seek(size - cap)
            raw = fh.read()
    except OSError:
        return []
    text = raw.decode("utf-8", "replace")
    if size > cap:
        text = text.split("\n", 1)[-1]        # a torn first line is not a row
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue                           # torn tail: that row is not news
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _predating_floor() -> dict:
    """The recorded predating-loss floor, reconciled against landed rounds, for this run.

    The floor is the answer to the differential's own hole (#4678 clause 3):
    `_predating_baseline` subtracts the newest green run's loss set, so a round whose
    only act is to skip three tests WRITES the record that forgives the next hundred
    rounds for skipping those same three, and the round that opened the hole is never
    refused for opening it. A floor only ever shrinks, and only a LANDED round's durable
    retirement record shrinks it.

    `predating.reconcile` is the mechanism, and this is only the I/O around it: the
    bounded ledger tail it reconciles against, and the state directory it lives in. When
    it comes back unusable — no floor yet, a truncated seed, a store this revision cannot
    read — the caller keeps the differential and the count rail, and the note says which
    of the three rules graded the run.
    """
    try:
        return PR.reconcile(S.STATE_DIR, _predating_ledger_tail())
    except OSError as exc:
        # A store that cannot be read at all is not a floor forbidding nothing: the
        # caller's fallback is the differential, and `reconcile` raises on the write it
        # attempted so an unwedged state directory never reads as a clean floor.
        return {"usable": False, "reason": f"unreconcilable ({exc})",
                "round_id": None, "loss_nodes": [], "absent_files": []}


def _skip_ceiling(exclude_round: str | None = None) -> tuple[int, int | None]:
    """`(ceiling, base_skips)` for one run of the `tests` rung (#3143).

    `max(PYTEST_MAX_SKIPPED, base_skips + PYTEST_SKIP_HEADROOM)`, where
    `base_skips` is `_skip_base_median()` — so with the ledger of 2026-10-22
    (five newest green full rounds at 39 skips) the rail is 47, and with no
    ledger to read it is exactly `PYTEST_MAX_SKIPPED`, 40, which is the shape
    every unit test takes: `tests/conftest.py` points `LLOYD_AUTOMOD_STATE` at a
    scratch directory before `scripts.automod.state` is imported, so no test
    reads the machine's ledger and no test can widen the rail it is asserting
    against. That is also why the two constants are read HERE rather than baked
    into an expression at import: the vacuity guard patches
    `PYTEST_MAX_SKIPPED` to 10**12 on the live module and only diverges if the
    rung asks the module for the number when it needs it.
    """
    base = _skip_base_median(exclude_round=exclude_round)
    if base is None:
        return PYTEST_MAX_SKIPPED, None
    return max(PYTEST_MAX_SKIPPED, base + PYTEST_SKIP_HEADROOM), base


def _skip_ceiling_note(ceiling: int, base: int | None) -> str:
    """The clause that makes the margin readable from one round's report (#3143).

    All three numbers, in every rung detail, including the ones where the base is
    missing: a reader looking at `gate.json` a week from now has to be able to
    tell a rail that was derived from one that silently fell back to the floor,
    and `(base none, …)` is the only spelling that says which happened.
    """
    return (f"skip ceiling {ceiling} (base {'none' if base is None else base}, "
            f"headroom {PYTEST_SKIP_HEADROOM}, floor {PYTEST_MAX_SKIPPED})")


def _pytest_base_median(field: str, exclude_round: str | None = None) -> int | None:
    """Median `field` of the newest green FULL `tests` rungs, or None (#3250).

    `field` is `collected` or `passed`. Each is read from the rung's own `data` dict
    for the reason `_green_full_tests_data` gives: a detail string spells a green
    run's numbers differently from a refusal's, so a base built by parsing prose would
    mix two kinds of row into one median.

    The same walk as `_skip_base_median`, with the same reasons: newest-first by round
    ID and never by mtime, because a re-gate rewrites an OLD directory's mtime while
    leaving its round ID alone and a time-sorted base would silently re-include rows
    the ID sort has already superseded; stop at `PYTEST_SKIP_BASE_SAMPLES` accepted
    rows; read at most `PYTEST_SKIP_BASE_SCAN_CAP` directories, since the store holds
    ~2,070 of them and a full stat+read walk is 1.47s against 0.03s for the capped one
    and 0.08s for the whole listing. The accepted set is exactly what the skip rail
    accepts (rung `ok`, detail not `REUSED`, no `partial` key), so the two derived rails
    cannot disagree about which rounds the ledger is talking about.

    The round being gated is excluded from its own base: a round that could join its
    own base sets the floor it is then judged against, and one green full round is
    enough to pin it at its own `collected` forever.

    `S.ROUNDS_DIR` is read as an attribute of the imported `state` MODULE at call time,
    the same way the skip rail reads it, so a test moves the ledger with one
    `monkeypatch.setattr` and `scripts/maintenance/guard_vacuity.py` can point it at
    scratch between calls. Deliberately not memoized: #3143 found that a cached base
    makes a derived rail un-movable from the store, and a floor the probe cannot move
    is a floor the probe cannot prove. A rung whose `field` is absent or not an int is
    dropped from the median and does not consume a sample, so an unreadable summary
    lowers a floor rather than inventing one.
    """
    rounds_dir = S.ROUNDS_DIR
    if not rounds_dir.is_dir():
        return None
    try:
        dirs = sorted((d for d in rounds_dir.iterdir() if d.is_dir()),
                      key=lambda d: d.name, reverse=True)
    except OSError:
        return None
    rows: list[int] = []
    for d in dirs[:max(0, int(PYTEST_SKIP_BASE_SCAN_CAP))]:
        if exclude_round and d.name == exclude_round:
            continue
        data = _green_full_tests_data(d / "gate.json")
        if data is None:
            continue
        value = data.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            rows.append(value)
            if len(rows) >= max(1, int(PYTEST_SKIP_BASE_SAMPLES)):
                break
    if not rows:
        return None
    return int(statistics.median(rows))


#: Which module constant arms which derived floor, by name. `globals()[…]` below is how
#: the figure stays movable from the module: a dict of VALUES would be a snapshot, and a
#: snapshot is the thing #3143's note at `:131` forbids for a derived rail.
FLOOR_CONSTANT_NAMES = {"collected": "PYTEST_MIN_COLLECTED", "passed": "PYTEST_MIN_PASSED"}


def _one_pytest_floor(field: str, exclude_round: str | None) -> int:
    """The figure the `tests` rung applies for one count: `max(literal, fraction x base)`.

    The literal is looked up HERE, by name, in this module's own `globals()` at call
    time — not taken as a parameter. #3143's note at `:131` demands that a derived rail
    be movable from the module so `scripts/maintenance/guard_vacuity.py` can mutate
    `PYTEST_MIN_COLLECTED` / `PYTEST_MIN_PASSED` on the live module and the mutant's
    verdict actually diverges; a mutation that landed only in `_pytest_floors`, three
    frames up, would leave this function computing its fallback from the pre-mutation
    number and the probe's floor-at-0 mutant would still BLOCK the zero-pass case. The
    review of this round's first commit caught exactly that: `floor` as a parameter made
    the fallback read the unmutated 1000 and the clause could not be exercised from the
    store, so the node the review ran to grade it failed at the mutant half. Reading the
    name in the frame that applies it is what makes `monkeypatch.setattr(gate,
    "PYTEST_MIN_PASSED", 0)` mean what it says.

    Truncated with `int`, never `round`: rounding up would let a base that dipped by
    half a node lift the floor, and a rail a flaky week moves is the thing #2999
    refused for the skip margin. With no base the figure is the literal exactly, so a
    run with no ledger to read — every unit test here, and the probe's own scratch
    store — sees the number it saw before this derivation existed.
    """
    # An unarmed floor is not a floor, and the derivation may not invent one. A literal
    # of 0 is the documented "this guard never objects" (it is exactly what
    # `guard_vacuity.py`'s mutant sets, and it is what a person would set to take the
    # rail off), so a derived figure resurrecting it would make the constant unwritable
    # from the module — the same property #3143's note at `:131` protects by refusing to
    # cache the skip rail. Production arms both literals at 1000, so this branch is the
    # probe's and a human's, never a run's; without it the floor-at-0 mutant BLOCKS on
    # the live ledger like the guard does, and the two guards it exists to prove would
    # score DEAD-BRANCH instead of witnessed (#3250, measured on the live store:
    # `PYTEST_MIN_PASSED class=collected_not_run` went guard=BLOCK mutant=BLOCK).
    floor = globals()[FLOOR_CONSTANT_NAMES[field]]
    if floor <= 0:
        return floor
    base = _pytest_base_median(field, exclude_round)
    if base is None:
        return floor
    return max(floor, int(PYTEST_FLOOR_FRACTION * base))


def _pytest_floors(exclude_round: str | None = None) -> tuple[int, int, int | None, int | None]:
    """The two floors the `tests` rung applies: (collected, passed, base_coll, base_pass).

    `max(literal, PYTEST_FLOOR_FRACTION x median-of-five)` for each figure, so the
    literal is a floor on the floor: a suite that genuinely shrinks cannot take the
    applied figure below what it was when 1000 was a tenth of it, and the figure can
    only rise with the suite it is a fraction of. Both module globals are read here,
    at call time, for the reason spelled at their definitions — the vacuity probe
    mutates the live module and a figure captured once would blind it.

    With no readable base both are the literals exactly, which is what every unit
    test here sees (conftest points `LLOYD_AUTOMOD_STATE` at scratch) and what keeps
    the probe's floor-at-0 mutant diverging on a collected-but-not-run input: no base
    means the mutant really is a guard that never objects.

    Returned as a 4-tuple rather than cached, and the two bases come back with the
    two floors so `_tests_pass` can refuse naming the figure it applied — a rail
    nobody can read off `gate.json` is a rail nobody can debug a week later.
    """
    return (_one_pytest_floor("collected", exclude_round),
            _one_pytest_floor("passed", exclude_round),
            _pytest_base_median("collected", exclude_round),
            _pytest_base_median("passed", exclude_round))


def _pytest_floor_note(figure: int, floor: int, base: int | None, field: str) -> str:
    """The clause that names the pytest floor's derivation in one rung detail (#3250).

    The same four numbers `_skip_ceiling_note` has always printed — figure applied,
    base it came from, the multiplier, the literal it may not go under — because the
    lesson #3143 recorded is that a derived rail has to be readable from `gate.json`
    alone: `(base none, …)` is the only spelling that tells a reader a rail was
    derived and one that tells them it silently fell back to the literal.
    """
    return (f"{field} floor {figure} (base {'none' if base is None else base}, "
            f"fraction {PYTEST_FLOOR_FRACTION}, floor {floor})")



def contract_void_mark(item_id: int | None, *, ledger: Path | None = None) -> dict:
    """The latest `backlog_retriage` row for `item_id`, IF that mark voided it.

    A mark voids an item's confirmation exactly once, by `_after_mark`'s
    precedence (`backlog.py:3011` — a verdict row at or BEFORE the mark counts
    as no verdict at all), and it takes the item's front-matter clauses with
    it: after one, `item_contract` returns `clauses: []` for the contract a
    round was already graded on. That row is the event this path classifies,
    and its `previous_clauses` the text to grade instead.

    Returns `{}` — "nothing external emptied this" — when the item's
    confirmation still stands, when no mark exists, and when the ledger cannot
    be read. Those three read the same from here and are collapsed
    deliberately: the safe direction is to book the refusal the way an
    unconfirmed item's is booked — the pre-#4483 behaviour — rather than to
    call a contract failure an infra one.

    A `staticmethod` that takes the ledger because `_regate_after_move` asks
    this same question with no `Gate` in hand, and clauses 2 and 4 of #4483
    need ONE answer from both callers: two readers disagreeing about which
    mark voided an item would be this bug again in a new place.
    """
    if not item_id:
        return {}
    try:
        from scripts.automod import backlog as _B
        key = int(item_id)
        latest = _B.retriage_mark_rows(ledger=ledger or S.LEDGER_PATH).get(key)
        # `confirmed_verdicts` keeps only rows whose verdict is `confirmed` AND
        # which post-date the item's latest mark (`_after_mark`,
        # `backlog.py:3011`), so the item's ABSENCE from it is precisely "this
        # item has no standing confirmation" — there is no verdict vocabulary to
        # compare against, and an item whose confirmation is absent for a reason
        # other than a mark still has `latest` None and returns {} here.
        if latest and key not in _B.confirmed_verdicts(
                ledger=ledger or S.LEDGER_PATH):
            return latest
    except Exception as exc:  # noqa: BLE001 — classification, not verdict
        print(f"[gate] could not read retriage marks for item "
              f"{item_id}: {exc}")
    return {}

class Gate:
    def __init__(self, round_id: str, worktree: Path, base: str, *,
                 live_root: Path | None = None, skip_smoke: bool = False,
                 item_id: int | None = None):
        self.round_id = round_id
        self.worktree = Path(worktree)
        self.base = base
        self.live = live_root or LIVE_ROOT
        self.skip_smoke = skip_smoke
        # The backlog item this round implements, when the round said so
        # (`automod_start(item_id=…)`, recorded in run_spec.yaml). It is what
        # the review rung grades against; without it the rung records a skip.
        self.item_id: int | None = int(item_id) if item_id else None
        self._smoke_skip_reason = "not requested"
        self._smoke_skip_refused = ""
        self.python = self.live / ".venvs" / "lloyd" / "bin" / "python"
        # The same venv, for the same reason, and it belongs to the live root
        # rather than the round: the checker is part of the box, not part of the
        # candidate. #2450 measured 2026-10-09 that naming this interpreter with
        # `--pythonpath` is what makes the tree's own imports resolve — without
        # it torch/vllm imports degrade and the typing collapses to `Unknown`,
        # which is a measurement of nothing.
        self.pyright = self.live / ".venvs" / "lloyd" / "bin" / "pyright"
        self.home_isolation = "not requested"
        self._tests_lock: S.Lock | None = None
        # Set by _settle_before_suite when live HEAD moved while we waited for a
        # competing round to merge after taking gate-tests.lock. Gate.run honors it
        # by re-running the ladder from preflight while preserving the FIFO ticket.
        self._restart_from_preflight = False
        self.report = GateReport(round_id=round_id, base=base,
                                 head=W.head(self.worktree) or "")

    def _child_env(self, root: Path | None = None, *,
                   isolate_home: bool = False, live_data: bool = False) -> dict:
        """Environment for rungs that execute CANDIDATE code outside the canary.

        Only the canary redirected the self-modification state dir. The static,
        tests and venv rungs ran candidate code against the LIVE
        `~/.local/state/lloyd-automod/`, so a candidate test that forgot its
        isolation fixture could write a real `BROKEN` or `promotions-halted`
        flag, or append to the production audit trail — from inside the very
        gate that is supposed to be read-only judgment. Point them at scratch.

        `LLOYD_VOICE_ALERTS=0` for the same class of reason: `tests/conftest.py`
        sets it precisely because a test process that outlives itself will
        otherwise talk to the room.

        `isolate_home` points `HOME` at `<round>/home`, which makes
        `Path.home()/"lloyd"` the worktree — the whole reason `worktree.py` lays
        a round out that way, and a thing this function did not do until
        2026-09-22. It is ON for the rungs that execute CANDIDATE TEST CODE
        (`tests`, the base probe, the flake re-confirm) and off elsewhere: the
        other rungs run scripts this repo controls from the round's worktree,
        which needs no home to be the round's in order to import the round's
        code. Fails open to the
        real home, loudly and on the record — `self.home_isolation` rides onto
        the tests rung's data, because a silent downgrade here is
        indistinguishable from the isolation working.

        `LLOYD_DATA` is set on every call, whatever `isolate_home` says: runtime
        data lives outside the tree, so the worktree no longer isolates it by
        being where it is. Default is the round's own root. `live_data` names the
        PRODUCTION root instead, for the scripts that write a live baseline on
        purpose (`tool_choice`) — and it has to name it, not omit it. Unset made
        the child inherit a data root from which tree it happened to run in, and
        a worktree keeps its data inside itself (`app.data_root` rule 3), which
        is where the baseline would go and die.
        `tests/test_gate_prompt_surface_rung.py::test_the_live_data_root_is_named_so_the_baseline_outlives_the_round`
        is that rule, and the reason this parameter is a name and not an absence.
        """
        scratch = W.round_dir(self.round_id) / "gate-state"
        (scratch / "automod").mkdir(parents=True, exist_ok=True)
        (scratch / "guardian").mkdir(parents=True, exist_ok=True)
        # Every child's temp files go on disk (`TMPDIR`): pytest's basetemp,
        # conftest's scratch roots, whatever a test hands `tempfile`. `/tmp` on
        # this box is a 1M-inode tmpfs that the suite's own leftovers have
        # filled twice (2026-09-22, 2026-09-29), and a full `/tmp` turns every
        # `tmp_path` fixture into an error — and worse (see `_scratch_dir`).
        # SHORT, and not under the round dir: see `_child_tmpdir`.
        tmp = _child_tmpdir(self.round_id)
        self._child_tmp = tmp
        home = Path.home()
        if isolate_home:
            try:
                home = W.ensure_round_home(self.round_id)
                self.home_isolation = f"round home ({home})"
            except Exception as exc:
                self.home_isolation = (f"FELL BACK to the real home "
                                       f"({type(exc).__name__}: {exc})")
                print(f"[warn] {self.home_isolation}: candidate tests can reach "
                      f"{Path.home() / 'lloyd'} through Path.home()")
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(home),
            "PYTHONPATH": str(root or self.worktree),
            "LLOYD_AUTOMOD_STATE": str(scratch / "automod"),
            "LLOYD_GUARDIAN_STATE": str(scratch / "guardian"),
            "LLOYD_VOICE_ALERTS": "0",
        }
        if tmp is not None:
            env["TMPDIR"] = str(tmp)
        if live_data:
            from app.data_root import production_data_root
            env["LLOYD_DATA"] = str(production_data_root())
        else:
            data = W.round_data_root(self.round_id)
            data.mkdir(parents=True, exist_ok=True)
            env["LLOYD_DATA"] = str(data)
        return env

    # ── rung reuse ─────────────────────────────────────────────────────
    #
    # A gate with review runs 7-12 minutes and every re-gate replays the whole
    # ladder, so a 60-minute round gets about one fix cycle. But the ladder
    # short-circuits at the first failure, so after a review refusal only the
    # rungs BEFORE review have a cached pass — `frontend` and `tests`, about
    # 146 s. The larger win is the promoter's rebase chase, which re-runs the
    # ladder twice more against a moved base for a diff that has not changed.
    #
    # Four conditions, all of them about "is this still the same question":
    # the config allows it, the base has not moved (a rebase changes what the
    # diff MEANS), the entry is fresh, and the cached head is an ancestor of
    # this one. Per-rung rules then ask whether the delta since that head
    # could have changed the answer.
    REUSE_MAX_AGE_S = 3600

    def _reuse_path(self) -> Path:
        return W.round_dir(self.round_id) / "gate-state" / "rung_cache.json"

    def _reuse_load(self) -> dict:
        try:
            return json.loads(self._reuse_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _reuse_save(self, name: str, data: dict) -> None:
        """Record a genuine pass. Wholly guarded: a cache is not the gate.

        Every attribute this touches is one a caller could have left off —
        the test stubs build a Gate without a worktree — and a rung that
        passed must never be reported as failed because its bookkeeping did.
        """
        if not _gate_cfg("reuse_rungs", True):
            return
        try:
            head = W.head(self.worktree) or self.report.head or ""
            if not head:
                return
            cache = self._reuse_load()
            cache[name] = {"base": self.base, "head": head, "ts": time.time(),
                           "data": data or {}}
            path = self._reuse_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 — a cache is not the gate
            print(f"[warn] could not write the rung cache: {exc}")

    def _reuse(self, name: str) -> tuple[dict, str] | None:
        """The cached pass for `name`, if it still answers the question.

        Guarded end to end for the same reason `_reuse_save` is: a failure to
        READ the cache must run the rung, never skip it.
        """
        try:
            return self._reuse_inner(name)
        except Exception as exc:  # noqa: BLE001 — fail toward running it
            print(f"[warn] rung cache unreadable for {name}: {exc}")
            return None

    def _reuse_inner(self, name: str) -> tuple[dict, str] | None:
        if not _gate_cfg("reuse_rungs", True):
            return None
        if name in ("preflight", "static", "review"):
            # `preflight` rebases and must always run; `static` is
            # milliseconds; `review` has its own patch-id reuse, which is a
            # stronger test than "no relevant file changed".
            return None
        cache = self._reuse_load()
        entry = cache.get(name)
        if not isinstance(entry, dict):
            return None
        head = W.head(self.worktree) or self.report.head or ""
        old_head = str(entry.get("head") or "")
        if not head or not old_head:
            return None
        if str(entry.get("base") or "") != self.base:
            return None      # a rebase changed what the diff means
        max_age = float(_gate_cfg("reuse_max_age_s", self.REUSE_MAX_AGE_S))
        if time.time() - float(entry.get("ts") or 0) > max_age:
            return None
        if old_head != head:
            anc = _run(["git", "merge-base", "--is-ancestor", old_head, head],
                       cwd=self.worktree, timeout=30)
            if anc.returncode != 0:
                return None
        delta = [p for p in _run(
            ["git", "diff", "--name-only", "--no-renames", f"{old_head}..{head}"],
            cwd=self.worktree, timeout=60).stdout.splitlines() if p.strip()]
        why = self._reuse_rule(name, delta, cache)
        if why is None:
            return None
        return entry.get("data") or {}, why

    @staticmethod
    def _reuse_rule(name: str, delta: list[str],
                    cache: dict | None = None) -> str | None:
        """Why this rung's answer cannot have changed, or None.

        `cache` is the rung cache `entry` came from, and only one name needs it:
        a reused `canary_boot` must imply a reused `canary_smoke`, because the
        boot is what builds the `_canary` object the smoke dereferences IN THIS
        PROCESS. Reuse is per-name, so the cache can hold the green boot and no
        smoke at all — only a passing rung is saved, and a smoke that genuinely
        failed leaves nothing — which is exactly the re-gate that most needs the
        live turn. Refusing there costs one ~30 s boot; skipping it cost 5 gate
        rows reading as `AttributeError: 'NoneType' object has no attribute
        'smoke'` at 0.0s across 4 rounds. A caller that passes no cache cannot
        show the invariant, so it does not get the boot.
        """
        if name == "canary_boot" and not isinstance((cache or {}).get("canary_smoke"),
                                                    dict):
            return None
        if not delta:
            return "nothing committed since"
        if name == "frontend":
            # The second of the two callers of the one predicate (#3770 clause 3). It spells
            # the question as a delta rather than as a diff, which is why it is a separate
            # call and not a shared variable — but the ANSWER has to come from the same
            # function, or fixing rung_frontend's filter leaves this reusing the previous
            # green for exactly the chrome-only commit that filter now catches.
            if frontend_changed(delta):
                return None
            return "no frontend path in the delta"
        if name == "venv":
            if any(p in ("requirements.txt", "requirements.lock") for p in delta):
                return None
            return "no requirements path in the delta"
        if name in ("canary_boot", "canary_smoke", "drill"):
            # A canary boots the candidate: any code change invalidates it.
            if all(TP.is_test_path(p) or p.endswith(".md") for p in delta):
                return "only tests and docs in the delta"
            return None
        if name == "prompt_surface":
            if any(p in Gate.PROMPT_SURFACE_PATHS
                   or p.rsplit("/", 1)[-1] in Gate.PROMPT_SURFACE_VAULT
                   for p in delta):
                return None
            return "no prompt-surface path in the delta"
        # `tests` is never reused bare — see `rung_tests`.
        return None

    # ── driver ─────────────────────────────────────────────────────────
    # How many node ids a gate ledger event carries per list.
    EVENT_ID_CAP = 50
    # Rungs whose SKIP writes no ledger row (`gate.json` still lists them).
    # A skipped `frontend`, `prompt_surface`, `venv` or `canary_smoke` is the
    # common case — ~1,900 zero-second rows a week that say only "not this
    # round" — and nothing reads them: `backlog._last_gate_per_round` keys a
    # failed run on its failing rung and a full pass on an ok `drill` row, so
    # `drill` is never on this list, skipped or not.
    QUIET_SKIP_RUNGS = frozenset({"frontend", "prompt_surface", "venv", "canary_smoke", "judgment_replay"})

    def _quiet_skip(self, name: str, data: dict, ok: bool = True) -> bool:
        return (ok and name in self.QUIET_SKIP_RUNGS
                and (data or {}).get("skipped") is True)

    def _rung(self, name: str, fn) -> bool:
        started = time.time()
        reused = self._reuse(name)
        if reused is not None:
            data, why = reused
            data = {**data, "reused": True}
            if name == "canary_smoke":
                # No turn ran: the cached trace describes an older commit, and
                # carrying it forward would read as this build's (#828).
                data = {k: v for k, v in data.items()
                        if k not in CS.TRACE_KEYS
                        and k not in ("trace_diff", "trace_baseline")}
                data.update(has_trace=False, no_trace_reason="reused")
            res = RungResult(name, True, f"REUSED ({why})", 0.0, data)
            self.report.rungs.append(res)
            if not self._quiet_skip(name, data):
                S.append_event({"event": "gate", "round_id": self.round_id, "rung": name,
                                "ok": True, "detail": res.detail, "reused": True,
                                "skipped": data.get("skipped") is True, "seconds": 0.0})
            print(f"[PASS] {name} (0.0s) {res.detail}")
            return True
        try:
            ok, detail, data = fn()
        except Exception as exc:
            # An erroring rung is a FAILED rung. Reading it as "didn't fail"
            # would silently remove a check, and there is no human tier here.
            ok, detail, data = False, f"{type(exc).__name__}: {exc}", {}
        res = RungResult(name, ok, _clip_detail(str(detail)), time.time() - started,
                         data or {})
        self.report.rungs.append(res)
        # `external_blocker` rides on the event, not only in the report:
        # `gate.json` lives in the round dir and is deleted with the worktree,
        # while `backlog.implemented_ids` has to answer "was this round's
        # failure its own fault?" long after the round is gone.
        event = {"event": "gate", "round_id": self.round_id, "rung": name,
                 "ok": ok, "detail": res.detail[:500],
                 # `is True`, not truthy: a rung's data is its own shape and
                 # an integer count in a key of this name is how the `tests`
                 # rung came to record itself skipped.
                 "skipped": (res.data or {}).get("skipped") is True,
                 "seconds": round(res.seconds, 2)}
        if (res.data or {}).get("external_blocker"):
            event["external_blocker"] = True
            event["external_failures"] = (res.data or {}).get("external_failures", [])
            # The COMMON blocker contract (2026-12-24): which outside cause, and when
            # to try again, survive on the durable row for the reaper to honour.
            for key in ("blocker_kind", "retry_after_s", "external_reason",
                        "lock_queue_ahead"):
                val = (res.data or {}).get(key)
                if val is not None and val != "":
                    event[key] = val
        # The fast tier's compact summary (2026-12-24): whether it ran, how big it
        # was, what it found and how long it took — the replay that measures it
        # has no other durable source once `gate.json` goes with the worktree.
        if isinstance((res.data or {}).get("fast_tier"), dict):
            event["fast_tier"] = res.data["fast_tier"]
        # A refused whole-suite re-run (#3205) needs its own named keys for the same
        # reason `external_blocker` does: the reason word survives only as far as
        # `detail[:500]`, and which files it refused over survives nowhere after
        # `gate.json` goes with the worktree. Without these the row of a round this
        # rung never judged is byte-identical to the row of a diff failure, which is
        # how three rounds came to spend an item's attempt on a timeout this rung
        # cannot have been blaming them for.
        # WHICH contract an emptied-contract refusal graded, and WHICH mark emptied it
        # (#4483). `external_blocker` alone says "not the diff's fault" but not which
        # mark row to go and read, and the mark's ts is the join key the owed
        # post-landing check needs. The reason word survives inside `detail[:500]`;
        # these two survive nowhere else once `gate.json` goes with the worktree, so
        # they ride the event for exactly the reason `external_blocker` does.
        for key in ("whole_suite_rerun_refused", "parallel_failing_files_total",
                    "parallel_failing_nodes_total", "serial_rerun",
                    "retriage_mark_ts", "contract_source", "lock_wait_s"):  # #4834 queue-vs-run
            val = (res.data or {}).get(key)
            if val or (val == 0 and key == "lock_wait_s"):  # 0.0 = no queueing: a number
                event[key] = val
        # #4834 step 1: the three axes ride the row too. `res.data` itself never
        # reaches the ledger — 0 of 7,383 `gate` rows over 90 days carried a `data`
        # or `buckets` key — so a score that lived only there would be unreadable by
        # the very replay it exists for. An empty dict means the scorer was off or
        # refused to guess, and is not written: absence and `unknown` stay distinct.
        _mr = (res.data or {}).get("merge_risk")
        if _mr:
            event["merge_risk"] = _mr
        # Whose failures a `tests` pass (or a mixed failure) carried, for the
        # same reason: the scorecard counts red-tree passes, and the next round
        # is told which ids are not its own, long after `gate.json` is gone.
        # `new_failures` joined the list for #2726: the list above was the whole
        # of what survived, so the durable row of a FAILED `tests` rung named
        # only the nodes the round was cleared of. Both `rung=tests` rows for
        # round SM_20261014_233144 in `promotions.jsonl` are exactly the 500
        # characters of `detail` above and carry no blamed node at all — which is
        # the same blind spot as #1610 (a truncated gate payload is not a
        # verdict), reached now inside the gate's own artifact.
        for key in ("new_failures", "pre_existing_failures", "flaky_node_ids",
                    "unattributed_failures", "parallel_only_owned"):
            ids = (res.data or {}).get(key)
            if ids:
                event[key] = list(ids)[:self.EVENT_ID_CAP]
        # The files a refused re-run refused OVER (#3205). Not node ids — the whole
        # point of the refusal is that no node is blamed, so the row has to carry the
        # census it refused on instead, under the same 50-id cap the rows above use.
        # `_tests_verdict`'s detail is cut at 500 characters on the way in, so this
        # is where the list actually is.
        files = (res.data or {}).get("parallel_failing_files")
        if files:
            event["parallel_failing_files"] = list(files)[:self.EVENT_ID_CAP]
        if (res.data or {}).get("red_tree_item"):
            event["red_tree_item"] = res.data["red_tree_item"]
        # The review rung's two verdicts ride the event for the same reason:
        # `backlog.implement_outcomes` reads them long after the round dir is
        # gone, and the findings are what the next round is told.
        for key in ("review_retry", "review_premise_unsound"):
            if (res.data or {}).get(key):
                event[key] = True
        for key in ("review_findings", "review_summary", "review_attempt"):
            if (res.data or {}).get(key):
                event[key] = (res.data or {})[key]
        # The vet's record rides the event because it is the record of a rung
        # that never fails, and #679's soak asks a question only the ledger can
        # answer months later: "did the vet run on every landing, and what did
        # it see?". `gate.json` is copied by the landing and deleted with the
        # worktree, so a non-blocking observation preserved only there has no
        # denominator. Compact by construction — status, counts, labels, the
        # totals — so an always-present rung does not bloat the ledger.
        # #3930's recovery record rides the same event for the same reason
        # `vet`'s does, and it is `REC.to_event`'s shape: the contract (empty vs
        # declared), the declared surface names, whether each witness was read,
        # the verifier's three-state verdict, and the `unrecoverable` list. The
        # split #3930's acceptance publishes — verified restore / unrecoverable /
        # empty contract over 30+ rounds — is a count over landings, and
        # `gate.json` is deleted with the worktree, so without this the
        # denominator is itself unrecoverable.
        if (res.data or {}).get("recovery"):
            event["recovery"] = REC.to_event(res.data["recovery"])
        if (res.data or {}).get("vet"):
            v = res.data["vet"]
            event["vet"] = {"status": v.get("status"),
                            "observe_only": True,
                            "counts": v.get("counts") or {},
                            "labels": v.get("labels") or [],
                            "totals": v.get("totals") or {}}
        # The type-check rung's record beside the vet's, for the same reason and
        # with the same shape (#2450). Its whole acceptance argument is a rate
        # over real rounds — how often a pyright delta is non-empty, and whether
        # it is ever right — and a rate needs a denominator. `gate.json` is
        # deleted with the worktree, which is exactly how #679's owed-check would
        # have lost the vet's. A skipped round (no python changed) still writes
        # the record, because "it ran and found no python" is a denominator row.
        if (res.data or {}).get("pyright"):
            p = res.data["pyright"]
            event["pyright"] = {"status": p.get("status"),
                                "observe_only": True,
                                "counts": p.get("counts") or {},
                                "labels": p.get("labels") or [],
                                "totals": p.get("totals") or {}}
        # The code-shape rules' record beside the vet's and pyright's, same shape
        # for the same reason (#2574): its acceptance is a rate over live traffic
        # — did it run on every landing with python changes, and how many of its
        # hits were real — and a rate needs every row. `gate.json` goes with the
        # worktree, which is the finding #679 left behind and this copies. A round
        # that changed no python still writes the row: "ran, found no python" is a
        # denominator, not a blank.
        if (res.data or {}).get("code_rules"):
            c = res.data["code_rules"]
            event["code_rules"] = {"status": c.get("status"),
                                   "observe_only": True,
                                   "counts": c.get("counts") or {},
                                   "labels": c.get("labels") or [],
                                   "totals": c.get("totals") or {}}
        if (res.data or {}).get("predating_status"):
            # The `tests` rung's lineage dimension (#4548), on the durable event by the
            # mechanism #679's `vet` record established and for the identical reason:
            # `gate.json` goes into the worktree's grave at landing, and this
            # dimension's acceptance IS a rate over real landings — "over the next 10
            # rounds these figures rode the event on 100% of full-run rows" is not a
            # sentence anyone can check against a store that never carried them.
            # `predating_reasons` is why an `unevaluated` row is honest rather than
            # merely absent, so it rides too.
            # ONE definition of what rides, in `predating.to_event`, reading the
            # rung's `predating_*` names: a unit test and the live ladder then cannot
            # disagree about the shape of the row the owed audit counts.
            event.update(PR.to_event(res.data or {}))
            # Which run a PARTIAL rung's figures came from. `predating_partial_run`
            # says the predating suite was not re-exercised; the head says when, and
            # a reader deciding whether a stale lineage figure still evidences
            # anything needs the stamp, which lives inside the head sha's round.
            if (res.data or {}).get("predating_partial_run"):
                event["predating_partial_run"] = True
                event["predating_carried_from_head"] = str(
                    (res.data or {}).get("predating_carried_from_head") or "")
        if not self._quiet_skip(name, res.data or {}, ok):
            S.append_event(event)
        if ok:
            self._reuse_save(name, res.data)
        print(f"[{'PASS' if ok else 'FAIL'}] {name} ({res.seconds:.1f}s) {res.detail[:160]}")
        return ok

    def start_live_strays(self) -> None:
        """Snapshot the live checkout's untracked paths, before any rung writes.

        #1906: a worker whose Bash starts in the live tree leaves files there, and the
        only notice was datawatch's hourly "Runtime data is being written into the
        code tree" alert — hours later, naming no round. The gate process runs for
        every round and touches that tree anyway, so it is the one place that can say
        which round a path appeared during. Called first, so the baseline cannot be
        polluted by this round's own canary or candidate venv.

        Records nothing when the tree cannot be read: a missing baseline has to stay
        missing so `end_live_strays` can report `unknown`. An empty list substituted
        here would publish the loudest possible false clean — every pre-existing stray
        credited to no one, and read as proof the fix worked.
        """
        try:
            from app import live_strays
            self._live_strays_base = live_strays.untracked(self.live)
        except Exception as exc:  # noqa: BLE001 — the ladder outranks the witness
            self._live_strays_base = live_strays.UNREADABLE
            print(f"[live-strays] baseline unreadable: {type(exc).__name__}: {exc}")

    def end_live_strays(self) -> None:
        """Append what appeared in the live tree during this round, and to whom.

        One `round_live_strays` row per round, in the promotion ledger the guardian and
        the owed-check job already read. An empty list is the good outcome and is
        written anyway: the owed measure is the per-round record, and a clean run that
        records nothing is indistinguishable from a check that never ran.

        The baseline is the tree as `round.start` recorded it in this round's own
        directory, not the tree as the gate first saw it. The gate opens AFTER the
        implement turn, so subtracting only its own snapshot leaves a path the implement
        turn wrote inside both reads and therefore unnamed — the one window in which a
        worker whose Bash starts in the tree actually writes, and the difference between
        the round naming its own stray and an hourly datawatch alert naming the tree
        five hours later. Where no round baseline exists, the gate's snapshot is still a
        real window and is recorded as one, but labelled: `stray_window` says
        `gate_ladder_only` and `implement_turn_measured` says false, so a clean ladder
        can never be read as a clean round.
        """
        try:
            from app import live_strays
            now = live_strays.untracked(self.live)
            # `appeared` returns the paths, or None when either reading is missing — the
            # type carries the difference, so an empty list here always means the two
            # reads really happened and were equal.
            paths = live_strays.appeared(live_strays.read_baseline(self.round_id), now)
            window = "since_round_start"
            if paths is None:
                paths = live_strays.appeared(
                    getattr(self, "_live_strays_base", live_strays.UNREADABLE), now)
                window = "gate_ladder_only"
            row = {"event": "round_live_strays", "round_id": self.round_id}
            if paths is None:
                row["stray_status"] = "unknown"
                row["stray_reason"] = ("live tree unreadable at gate end" if now is None
                                       else "no baseline for this round: neither its "
                                            "round_start record nor the gate's own "
                                            "snapshot could be subtracted")
            else:
                row["stray_status"] = "recorded"
                row["stray_window"] = window
                row["implement_turn_measured"] = window == "since_round_start"
                row["strays"] = paths[:20]
                row["stray_count"] = len(paths)
            S.append_event(row)
            if paths:
                print(f"[live-strays] {self.round_id} left {len(paths)} untracked "
                      f"path(s) in {self.live}: {', '.join(paths[:5])}")
            elif paths is None:
                print(f"[live-strays] {self.round_id}: unknown "
                      f"({row['stray_reason']})")
        except Exception as exc:  # noqa: BLE001 — the verdict outranks the witness
            print(f"[live-strays] {self.round_id}: record failed "
                  f"{type(exc).__name__}: {exc}")

    def run(self) -> GateReport:
        # The live tree is snapshotted before the first rung. It is the FALLBACK
        # baseline — the primary one is the set `round.start` recorded, which reaches
        # back over the implement turn that runs before this process exists (#1906).
        self.start_live_strays()
        # `canary_smoke` is ALWAYS on the ladder. It used to be omitted when
        # `skip_smoke` was passed, so a skipped rung left no trace at all: the
        # report listed seven rungs and a reader had to know the eighth existed
        # to notice it was gone. A skip is now a recorded rung that says so.
        # `vet` is second, immediately behind the scope check that shares its
        # inputs (a resolved base, the enumerated change set) and costs about as
        # much: it is the only rung that reads the change set itself rather than
        # the behaviour it produces, so it runs before anything is executed —
        # before compileall imports the candidate, long before a canary boots
        # it. Observe-only today, so its position is about when the record is
        # written, not about what can fail.
        # `pyright` is third, directly behind the rung whose shape it copies:
        # both are deltas over the round's own files, both need a base to
        # subtract, and a new type error is worth minutes rather than hours —
        # which is why it sits before anything in the suite runs. Observe-only,
        # so its position is about the record, not about what can fail.
        # `code_rules` rides immediately behind `vet` for the reason `vet` is
        # there: both read only what preflight resolved (the base, the worktree),
        # both cost seconds, both are observe-only judgements of the change set
        # itself rather than of the behaviour it produces — so both report before
        # anything in the ladder executes the candidate.
        # `prose_consumers` rides immediately behind `pyright` because it asks
        # the same question of the same two trees and gets the other answer:
        # `pyright` resolves the INBOUND CALLERS pyright can see, and stops at the
        # code boundary by construction (`cwd=str(tree)` in typecheck). The
        # durable consumers of a retired name are prose — SKILL.md files, task
        # files that store commands verbatim, notes — which no rung reads and the
        # `tests` rung deliberately excludes. One grep and one base image, so it
        # costs seconds and belongs before anything in the suite runs. Observe-only
        # like the three rungs beside it (#3538): #882 measured 11% precision on a
        # prose-cite extractor, and the item labels hits over 20 landed rounds
        # before anyone is allowed to act on one.
        ladder = [("preflight", self.rung_preflight), ("vet", self.rung_vet),
                  ("code_rules", self.rung_code_rules),
                  ("recovery", self.rung_recovery),
                  ("static", self.rung_static),
                  ("pyright", self.rung_pyright),
                  ("prose_consumers", self.rung_prose_consumers),
                  ("frontend", self.rung_frontend),
                  ("tests", self.rung_tests),
                  ("prompt_surface", self.rung_prompt_surface),
                  ("review", self.rung_review),
                  ("venv", self.rung_venv), ("judgment_replay", self.rung_judgment_replay),
                  ("canary_boot", self.rung_canary_boot),
                  ("canary_smoke", self.rung_canary_smoke),
                  ("drill", self.rung_drill)]

        # And the skip is refused while the engine is answering. The flag is
        # for a machine with no vLLM, not for a round that would rather not
        # spend 30 seconds on a real turn.
        if self.skip_smoke:
            up, why = engine_reachable(self.live)
            self._smoke_skip_reason = why
            if up:
                self.skip_smoke = False
                self._smoke_skip_refused = why

        # Two gates at once (`workers.sources.autocode.max_inflight` > 1, or a
        # person's CLI round beside the loop's) share two things no worktree
        # isolates: the canary's fixed ports, which the drill reuses, and the
        # machine the full suite runs on — tests that bind loopback ports and
        # a ~6 minute CPU-bound run that two copies would each stretch past
        # the other's timeouts. Each is queued for, not refused: the wait is
        # minutes, and a `port already in use` failure would spend a review
        # attempt on a round that did nothing wrong. The review rung, the
        # long one, overlaps freely.
        ladder = [(n, self._serialized(n, f)) for n, f in ladder]
        self._canary: C.Canary | None = None
        self._canary_lock: S.Lock | None = None
        self._review_prefetch = None
        try:
            restarted = False
            idx = 0
            while idx < len(ladder):
                name, fn = ladder[idx]
                idx += 1
                if name == "tests":
                    # An operator hold refuses every grade, so a round that owes one
                    # does not spend a tests run first (finding 4, 2026-12-24).
                    held = self._review_hold_answer()
                    if held is not None:
                        self._rung("review", lambda: held)
                        self.report.ok = False
                        return self.report
                    # The review's grading turn starts now and is joined at
                    # the review rung (`_take_review_prefetch`).
                    self._start_review_prefetch()
                if not self._rung(name, fn):
                    # #5420: if the tests rung signalled a restart from preflight
                    # (live HEAD moved while we waited for a competing round to
                    # merge after taking gate-tests.lock), re-run the whole ladder
                    # from preflight. Preflight rebases onto the new live HEAD, so
                    # static, pyright, frontend and every rung before tests are
                    # judged on the rebased tree. The round keeps its FIFO queue
                    # ticket throughout — we never left the queue.
                    if (name == "tests" and not restarted
                            and getattr(self, "_restart_from_preflight", False)):
                        restarted = True
                        self._restart_from_preflight = False
                        print(f"[restart] {self.round_id}: live HEAD moved during "
                              f"settle wait; re-running ladder from preflight")
                        # Discard cached rungs so every rung re-runs on the new base.
                        try:
                            self._reuse_path().unlink()
                        except Exception:  # noqa: BLE001
                            pass
                        # Restart from the beginning; preflight will rebase.
                        idx = 0
                        continue
                    self.report.ok = False
                    return self.report
            self.report.ok = True
        finally:
            # Recorded before the rest of the teardown, while the paths this round
            # wrote are still the freshest thing in the tree.
            # The pre-flight block goes on in the SAME finally, so a round that stopped at
            # `static` still records whether it replayed a proposed check — a field that
            # only appeared on green gates would be missing on exactly the rounds whose
            # check was most worth measuring. Reading it changes no verdict (#4074 step 5).
            self.report.pre_replay = pre_replay_block(self.round_id)
            # Spoken once per round, whatever the diff added. A round that proposed no check
            # and so ran no replay has to be countable as an absent one, or #4074 step 5's
            # tally of qualifying rounds is a count kept over silence. The line is the block
            # read aloud and no rung reads its text: `gated_on` is in it for that reason.
            print(pre_replay_report_line(self.report.pre_replay))
            self.end_live_strays()
            # A gate that stopped before the review rung judged nothing: the
            # prefetch leaves no event and spends no attempt.
            self._discard_review_prefetch("the gate stopped before the review rung")
            # The children's TMPDIR, which lives outside the round dir and so
            # would outlive it; a killed gate's copy is pruned by the next one.
            _drop_child_tmpdir(getattr(self, "_child_tmp", None))
            if getattr(self, "_canary", None):
                try:
                    self._canary.stop()
                except Exception:
                    pass
            if self._canary_lock is not None:
                self._canary_lock.release()
                self._canary_lock = None
        return self.report

    # How long a rung queues for a resource another gate holds: a full suite
    # is ~6 min and a canary + drill under two, so this is several of either.
    SERIAL_MAX_WAIT = 2400.0

    def _serialized(self, name: str, fn):
        """`fn`, holding the machine resource the rung `name` needs.

        `tests` holds its lock for the rung. `canary_boot` takes the canary
        lock and KEEPS it — smoke and the drill use the same ports — until
        `run`'s `finally` releases it. A reused rung never reaches here
        (`_rung` answers it first), so a reuse never queues.
        """
        if name == "tests":
            # 2026-12-24 (gate-tests review findings 2 and 7): the rung enters the
            # lock's FIFO queue first, runs its fast tier while queued (outside the
            # lock), and only then waits its turn. A queue that outlasts the derived
            # budget, or a suite subprocess that times out, is an EXTERNAL blocker
            # with a `blocker_kind`, never the round's own failed rung.
            return lambda: _tests_under_queue(self, fn)
        if name in ("canary_boot", "canary_smoke", "drill"):
            # All three, not only the boot: a reused `canary_boot` never runs
            # its wrapper, and the drill binds the ports whoever booted.
            def _ports():
                waited = time.time()
                if self._canary_lock is None:
                    lock = S.Lock(S.GATE_CANARY_LOCK_PATH, owner=f"gate-{self.round_id}")
                    lock.acquire_wait(self.SERIAL_MAX_WAIT)
                    self._canary_lock = lock
                waited = time.time() - waited
                ok, detail, data = fn()
                return ok, detail, {**(data or {}), "lock_wait_s": round(waited, 1)}
            return _ports
        return fn

    # ── rungs ──────────────────────────────────────────────────────────
    def rung_preflight(self):
        if S.is_halted():
            return False, f"promotions halted: {S.HALTED_PATH}", {}
        if S.is_broken():
            return False, f"guardian is in a BROKEN state: {S.BROKEN_PATH}", {}

        head = W.head(self.worktree)
        if not head:
            return False, "cannot read the worktree HEAD", {}

        # The gate records `head` and the promoter lands that sha, but `static`,
        # `tests` and the canary all run in the working directory. Until this
        # check, a clean tree was only asked for inside `W.rebase_onto`, i.e.
        # only when live HEAD had moved: 1,868 of 2,528 preflights (Oct-Nov
        # 2026 ledger) passed with nobody having looked, and where the check
        # did run it refused 5 of 608. A file the round wrote and never
        # `git add`ed passes every rung from disk and is absent from the commit
        # that lands. Untracked counts (ignored paths do not): that file is the
        # case. The round's own state, so no exemption.
        status = _run(["git", "--no-optional-locks", "-C", str(self.worktree), "status", "--porcelain"])
        if status.returncode != 0:
            return False, "cannot read the worktree's status", {}
        uncommitted = [ln[3:] for ln in status.stdout.splitlines() if ln.strip()]
        if uncommitted:
            shown = ", ".join(uncommitted[:8]) + (
                f" (+{len(uncommitted) - 8} more)" if len(uncommitted) > 8 else "")
            return False, (f"worktree has uncommitted changes — the gate would test files "
                           f"the commit at {head[:8]} does not contain: {shown}. Commit them "
                           f"(or remove what is scratch) and gate again"), {
                               "uncommitted": uncommitted[:50]}

        data: dict = {}
        live_head = _run(["git", "-C", str(self.live), "rev-parse", "HEAD"]).stdout.strip()
        if live_head != self.base:
            # The tree is shared: a human commits to `main` while a round is
            # open. Until 2026-09-09 this was a refusal — "something landed
            # under you; abort and re-cut" — which threw the round's diff away
            # to be reapplied by hand onto a base one commit newer. The rebase
            # is that reapplication and the rest of the ladder is the retest:
            # every rung below runs against the round's change ON TOP of what
            # landed, which is the only thing worth testing. Only a conflict
            # fails, and it names the files.
            # `upstream`: replay only the round's own commits, never a base
            # the guardian reset away (see `W.rebase_onto`).
            ok, why, conflicts = W.rebase_onto(self.worktree, live_head, upstream=self.base)
            if not ok and conflicts:
                return False, (f"live HEAD moved: {live_head[:8]} != base "
                               f"{self.base[:8]}, and rebasing onto it conflicts in "
                               f"{conflicts} — resolve in the worktree and gate again "
                               f"(the rebase was aborted; the worktree is as it was)"), {
                                   "external_blocker": True, "conflicts": conflicts,
                                   "moved_to": live_head}
            if not ok:
                # The worktree itself refused: uncommitted changes. That is
                # the round's own state, and no exemption.
                return False, f"live HEAD moved: {live_head[:8]} != base {self.base[:8]}, but {why}", {
                    "moved_to": live_head}
            old_base, old_head = self.base, head
            self.base = live_head
            head = W.head(self.worktree) or ""
            if not head:
                return False, "cannot read the worktree HEAD after rebase", {}
            data["rebased"] = {"from": old_base, "onto": live_head,
                               "old_head": old_head, "new_head": head}
        # `gate.json` is what `land` reads its base and head from, and after a
        # rebase both have moved.
        self.report.base = self.base
        self.report.head = head

        anc = _run(["git", "-C", str(self.live), "merge-base", "--is-ancestor",
                    self.base, head])
        if anc.returncode != 0:
            return False, "candidate is not a descendant of base — not a fast-forward", data
        if W.has_merge_commits(self.live, self.base, head):
            return False, "candidate contains merge commits", data

        changed = W.changed_paths(self.worktree, self.base)
        self.report.changed_paths = changed
        if not changed:
            return False, "no changes to promote", data

        # Uncommitted edits in production are tolerated when they are not in
        # the round's diff: a fast-forward of disjoint paths leaves them
        # exactly where they are, and refusing on any dirt at all is what cost
        # #447 its 587 lines while an unrelated file sat modified for an hour.
        # Overlap is the real hazard — two writers on one file — and the
        # refusal names it. Still not the round's fault, so still no attempt
        # spent.
        dirty = W.dirty_paths(self.live)
        overlap = sorted(set(dirty) & set(changed))
        if overlap:
            # The wording is part of this refusal's contract (#1038). It used to
            # tell the round to get that edit out of the way and retry, which in
            # practice meant the live checkout's one global LIFO working-tree
            # stack — a structure every author of this checkout shares, so a
            # round that writes there is rearranging somebody else's in-flight
            # work. That has already cost somebody their only copy: on
            # 2026-09-11 a round implementing an unrelated item popped #573's
            # recovered 136-line diff off the stack and it had to be rebuilt by
            # hand. The rule, with the command spelled out, is the read-only
            # bullet in the automod skill's Boundaries. And nothing in this rung
            # needs a clean live tree — the paragraph above tolerates disjoint
            # dirt — so there is never anything worth moving.
            return False, (f"live tree has uncommitted edits in paths this round also "
                           f"changes: {overlap} — two writers on one file. Report the "
                           f"paths and who is editing them: the live edit is not yours "
                           f"to commit and not yours to move out of the tree, and this "
                           f"gate needs no clean live tree to run again"), {
                               **data, "external_blocker": True,
                               "dirty_paths": dirty[:20], "overlap": overlap}
        if dirty:
            data["dirty_tolerated"] = dirty[:20]

        def _both_sides(path: str) -> tuple[str, str]:
            # The base and the committed candidate, the pair `changed_paths`
            # diffed. A side that does not exist raises: a new or deleted
            # config file is not a comment edit.
            sides = []
            for rev in (self.base, "HEAD"):
                r = W.git(self.worktree, "show", f"{rev}:{path}")
                if r.returncode != 0:
                    raise FileNotFoundError(f"{rev}:{path}")
                sides.append(r.stdout)
            return sides[0], sides[1]

        ok, reason, buckets = spec.check_scope(changed, contents=_both_sides)
        # #4834 step 1, observe-only. The same three axes `round.start` records,
        # computed here because this is the first rung with a diff to score and the
        # only place `buckets` exists, so `damage` reads this call's classification
        # instead of running a second one. Imported lazily so the gate's import graph
        # gains one module and the harness package stays out of it. Nothing on this
        # ladder reads the value: it is recorded for the replay that decides whether
        # any of it may change a cost, and it lands in both return arms below because
        # a round refused at preflight is a data point for that replay too.
        from scripts.automod import merge_risk as MR
        # `getattr`, not `self.live_root`: the attribute belongs to a constructor
        # some of the ladder's own tests build around, and an observer that could
        # raise would be a rung that fails a round for a reason outside the diff.
        axes = MR.event_at(Path(getattr(self, "live_root", None) or self.worktree),
                           self.base, buckets=buckets)
        if axes:
            data["merge_risk"] = axes
        if not ok:
            return False, reason, {**data, "buckets": buckets, **_shrink(buckets)}

        if self.item_id:
            # Zero-cost fail-fasts for a round that has a contract. A round
            # with no clauses has nothing the review rung can grade; a
            # Python change with no test in the diff cannot have pinned any
            # clause (the implement prompt demands a pinning test). Both are
            # the round's own, and both are cheaper to learn here than after
            # a 77 s test run. The contract is read through `_gate_contract`, not
            # `item_contract` directly: this is that first read, and the object returned
            # here is the one the review rung grades eight rungs later even if a
            # `backlog_retriage` mark voids the item in between (#4483).
            contract = self._gate_contract()
            if not contract["clauses"]:
                voided = self._voiding_mark_data()
                return False, (f"item #{self.item_id} has no acceptance clauses to judge "
                               f"against — the review rung cannot grade it"
                               + (f"; its confirmation was voided by the backlog_retriage "
                                  f"mark at ts={voided['ts']}, and that mark carried no "
                                  f"previous_clauses to grade instead" if voided else "")), {
                    **data, **self._contract_void_data()}
            py_changed = any(p.endswith(".py") and not TP.is_test_file(p, self.worktree)
                             for p in changed)
            if py_changed and not any(TP.is_test_path(p, self.worktree) for p in changed):
                return False, (f"item #{self.item_id} has {len(contract['clauses'])} acceptance "
                               f"clause(s) and this diff changes code with no test under "
                               f"a pytest testpath — nothing pins a clause"), data
            data.update(item_id=self.item_id, **IC.gate_data(self.item_id, self.base, self.worktree))
            data["clauses"] = len(contract["clauses"])

        # A busy port is a stale canary only when no gate holds the canary
        # lock. With two rounds at once the usual reason is the OTHER gate's
        # canary, which this gate queues for at `canary_boot`; failing here
        # refused SM_20260917_184334 two seconds into its gate, the first
        # time two gates overlapped at this rung.
        if not _canary_lock_held():
            for port in (C.cc.BACKEND_PORT, C.cc.MCP_PORT):
                if not C.port_free(port):
                    return False, f"canary port {port} is in use (stale canary?)", data

        detail = (f"{len(changed)} file(s) in scope"
                  + (f"; {len(buckets['protected'])} protected → drill required"
                     if buckets["protected"] else "")
                  # The config value lane (2026-10-05). A value change to
                  # config.yaml is boot-affecting, so it arms the drill the way
                  # a protected path does; and the canary rungs boot from the
                  # round's worktree (`C.Canary(round_dir, self.worktree, …)`
                  # in `rung_canary_boot`, `app.paths.LLOYD_HOME` being
                  # `__file__`-relative), so the candidate config.yaml IS the
                  # file `canary_boot` and `canary_smoke` exercise.
                  + (f"; {len(buckets.get('config_value') or [])} config value "
                     f"change → drill required"
                     if buckets.get("config_value") else ""))
        if data.get("rebased"):
            detail += (f"; rebased {data['rebased']['from'][:8]}→{live_head[:8]} — "
                       "every rung below judges the change on top of what landed")
        if dirty:
            detail += f"; tolerating {len(dirty)} uncommitted live path(s) outside this diff"
        return True, detail + _shrink_note(buckets), {"buckets": buckets, **data, **_shrink(buckets)}

    def rung_vet(self):
        """OBSERVE-ONLY structural vet of the change set (#679).

        Every other rung on this ladder asks whether the system still behaves;
        this one asks whether the change set is structurally what the round
        claims to have done — files emptied relative to base, binary blobs
        dropped into the tree, a diff far outside anything this repo lands. It
        is stdlib, deterministic, sub-second, and it blocks nothing: the
        violation list rides onto the report and the ledger event, and a person
        decides after a soak whether any of the three checks earns a `False`.
        (Backlog #679's acceptance: >=20 landings and <5% false flags first.)

        It never reports "clean" for a pass that could not run: an
        `unevaluated` result says `VET UNEVALUATED` in the detail and carries
        `status: unevaluated` in the data, which is why the soak's denominator
        is readable from the ledger rather than assumed.
        """
        res = V.vet_change_set(self.base, self.worktree)
        data = {"vet": res.to_dict()}
        totals = res.totals or {}
        counts = {k: sum(1 for v in res.violations if v.kind == k)
                  for k in (V.EMPTY_FILE, V.BINARY_ARTIFACT, V.DIFF_TOO_LARGE)}
        data["vet"]["counts"] = {k: n for k, n in counts.items() if n}
        # Two fields the SOAK needs and a verdict never does: `observe_only` so
        # no reader infers enforcement from a green rung, and `labels` — one
        # short string per finding, no prose — so the soak can tally kinds
        # across rounds without parsing detail text. Bounded, because a round
        # that trips the size ceiling writes one entry, not forty.
        data["vet"]["observe_only"] = True
        data["vet"]["labels"] = [v.label() for v in res.violations[:20]]
        if not res.evaluated:
            return True, f"observe-only: VET UNEVALUATED ({res.reason})", data
        if not res.violations:
            return True, (f"observe-only: clean — {totals.get('files', 0)} file(s), "
                          f"{totals.get('changed_lines', 0)} changed line(s) of "
                          f"{totals.get('max_diff_lines', 0)} allowed"), data
        listed = "; ".join(v.label() for v in res.violations[:6])
        more = f" (+{len(res.violations) - 6} more)" if len(res.violations) > 6 else ""
        return True, (f"observe-only: {len(res.violations)} violation(s) — "
                      f"{listed}{more}"), data

    def rung_code_rules(self):
        """OBSERVE-ONLY code-shape rules over the round's changed `.py` files (#2574).

        `vet` asks whether the change set is structurally what the round claims;
        `static` and `pyright` ask whether it parses and type-checks. Neither can
        say "this *shape* must not appear in a diff" about anything project-
        specific, so every code-shape defect this repo has recorded — a naive
        local timestamp in a machine-facing payload, a second writer of the
        knowledge graph, a guardian import that can never be staged — was
        defended only by somebody remembering the class. `code_rules.toml` is the
        surface where the class is written down, each rule citing the incident or
        doc claim that produced it, and this rung runs them over the round's diff
        on every round.

        Observe-only, on #2574's own split and #679's precedent: a hit never
        fails a round, and flipping a rule to blocking is a human ruling after a
        soak of at least 20 landings, not a commit to the rule file. The runner
        reads its rules from **its own checkout** — the live tree, since the gate
        always runs from the live tree — so a round cannot widen or narrow the
        rules it is judged by.

        Like `vet`, it never reports clean for a pass that could not run: an
        unreadable base, an unreadable file or a rule file the loader refuses
        reads `CODE RULES UNEVALUATED` in the detail and `status: unevaluated` in
        the data, so the soak's denominator comes off the ledger rather than from
        hope.
        """
        # Declared, not inferred. Without the annotation `res` is the join of the two
        # assignments below, and the `except` arm's `dict[str, str]` is what every later
        # read gets: `res.get("totals")` typed `str | None` and the rung's own summary line
        # indexed a string with `'suppression_markers'` — four pyright findings on the
        # observe-only rung's report path. An unparameterised `dict` is the type both arms
        # actually satisfy, and it is what `CR.run` returns.
        res: dict
        try:
            res = CR.run(self.base, self.worktree)
        except Exception as exc:                # noqa: BLE001 - read this
            # `_rung` turns an exception that escapes a rung into a FAILED rung, which is
            # right for every other rung and wrong here: this one may never block, by the
            # item's own acceptance clause. Without this arm a corrupt rule file, a
            # matcher that raises on a shape nobody planted, or a worktree that vanishes
            # mid-scan blocks the round for the fault of the instrument that is not
            # allowed to block — the inverse of the gap these rules exist to close,
            # where a `# noqa` cannot silence a rule. So the crash is recorded as
            # `unevaluated` with its type and message, which is also the only way the
            # soak learns the rule file is broken rather than clean.
            res = {"status": CR.UNEVALUATED,
                   "reason": f"the runner raised {type(exc).__name__}: {exc}"}
        data = {"code_rules": dict(res, observe_only=True)}
        if res.get("status") != CR.EVALUATED:
            return True, (f"observe-only: CODE RULES UNEVALUATED "
                          f"({res.get('reason') or 'no reason given'}) — no "
                          "verdict of any kind"), data
        hits = res.get("hits") or []
        totals = res.get("totals") or {}
        marker = (f"; {totals['suppression_markers']} suppression marker(s) "
                  "counted, none honoured") if totals.get("suppression_markers") else ""
        if not hits:
            return True, (f"observe-only: clean — 0 hit(s) over "
                          f"{totals.get('files', 0)} changed .py file(s), "
                          f"{res.get('rules_loaded', 0)} rule(s){marker}"), data
        listed = "; ".join(h["message"] for h in hits[:6])
        more = f" (+{len(hits) - 6} more)" if len(hits) > 6 else ""
        allowed = len(res.get("allowed") or [])
        allow = f"; {allowed} in the rule file's allowlist" if allowed else ""
        return True, (f"observe-only: {len(hits)} hit(s) — {listed}{more}{allow}"), data

    def rung_recovery(self):
        """OBSERVE-ONLY recoverability of the state OUTSIDE the diff (#3930).

        Every other rung asks whether the candidate still WORKS. This one asks
        whether the round could be UNDONE. `git revert` covers the tree, and the
        `drill` rehearses the guardian's rescue on a scratch clone of the tree
        plus a 200 from a health endpoint — but a round also mutates state no
        revert reaches, because that state changes as a CONSEQUENCE of applying
        the change (`promote._apply_service_changes` runs `supervisorctl
        reread`/`update`, links units into `~/.config/systemd/user`, restarts the
        guardian) and so is never a path in the diff. The backups of that state
        exist (hourly btrfs snapshot of the data root, daily `kg.sqlite` tarball,
        sha-guarded per-turn pre-images); nothing at the landing decision asks
        whether a restore of the state THIS round changed would work.

        For the three FILE-SCOPE surfaces it now does (#4082): this rung supplies a
        disposable copy, and `REC.build_recovery_record` applies the round's own
        changed bytes — read out of `self.worktree`, the round's committed tree —
        to that copy and unwinds them there, so the verdict for
        supervisor-program-definitions, systemd-user-unit-set and
        effective-runtime-config is a measured round-trip rather than a
        declaration. The copy is the only thing it writes: the live tree, the real
        unit directory and both stores are never written, and the rehearsal execs
        nothing — the `runner` it is handed raises if called, so no `supervisorctl
        reread`, no `systemctl --user daemon-reload`, no restart is reachable from
        here. The two stores and the guardian snapshot keep their old answers
        (`unevaluated`: the restore is coarser than one round; `unrecoverable`).

        Deterministic, stdlib, and it blocks nothing — on #679's precedent and for
        #679's reason: a verdict that cannot fail yet must not dress up as one that
        passed, and a `failed` rehearsal is an alert, not a veto, until a person
        rules on the split. So a crash inside the instrument is recorded as
        `unevaluated` and the round stands, exactly as `code_rules` handles its own
        runner raising: failing a round for the fault of a check that may not block
        is the inverse of the gap this rung exists to close. The record rides the
        ledger event through `REC.to_event`, the way `vet`'s and `pyright`'s do,
        because a verdict that only survives in `gate.json` has no denominator — and
        `to_event` carries the PER-SURFACE verdicts, which is the only form in which
        a rehearsal outlives the round.

        The cost is bounded to the contract: a round that declares no surface
        performs no witness read at all and makes no copy, and the scratch copy is
        made only for a surface that has a file-level undo to rehearse.
        """
        paths = list(self.report.changed_paths or [])
        scratch = None
        if any(s.op in REC.SCRATCH_INVERSES for s in REC.declare_surfaces(paths)):
            scratch = Path(tempfile.mkdtemp(prefix=f"recovery-{self.round_id}-"))
        try:
            rec = REC.build_recovery_record(paths, live_root=self.live,
                                            scratch_root=scratch,
                                            candidate_root=self.worktree)
        except Exception as exc:                       # noqa: BLE001 — see above
            return True, (f"observe-only: RECOVERY UNEVALUATED (the runner raised "
                          f"{type(exc).__name__}: {str(exc)[:200]}) — no verdict of "
                          "any kind"), {}
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
        detail = REC.record_summary(rec)
        if rec["verdict"] == REC.FAILED:
            # Still `True`: observe-only. The word has to be in the detail
            # because a person reading a ladder line at 3am scans for it.
            detail = f"RECOVERY MISMATCH — {detail}"
        return True, detail, {"recovery": rec}

    def rung_static(self):
        r = _run([str(self.python), "-m", "compileall", "-q", str(self.worktree)], timeout=300)
        if r.returncode != 0:
            return False, f"compileall failed: {(r.stdout + r.stderr)[-800:]}", {}

        # The single highest-value cheap check: an import-time failure is the
        # number one way a self-modification bricks the boot, and this catches
        # it in seconds without binding a port or running a startup hook.
        env = self._child_env()
        imp = _run([str(self.python), "-c", "import server, agent_mcp.main"],
                   cwd=self.worktree, env=env, timeout=180)
        if imp.returncode != 0:
            return False, f"import smoke failed: {(imp.stdout + imp.stderr)[-800:]}", {}

        # Stale line citations (`scripts/automod/reanchor.py`): seconds here instead of
        # a doc-claims refusal 25 minutes into the `tests` rung. Helper at the foot.
        stale = _stale_citations_verdict(self.worktree, self.base, self.report.head)
        if stale is not None and not stale[0]:
            return stale
        cite_note = f"; {stale[1]}" if stale is not None and stale[1] else ""
        cite_data = stale[2] if stale is not None else {}

        changed_py = [p for p in self.report.changed_paths if p.endswith(".py")]
        if not changed_py:
            return True, f"compiled; imports clean; no python changed{cite_note}", cite_data

        head_findings = _pyflakes(self.python, self.worktree, changed_py)
        # `_scratch_dir`, never a path read off a subprocess: see its docstring
        # for the day this line deleted the production tree.
        with_base = _scratch_dir(self.round_id, "pyflakes-base")
        try:
            # Same files as they stood at the merge base, so a pre-existing
            # finding on an untouched line cannot fail the gate. The tree has
            # 69 such findings; an absolute bar would be disabled within a day.
            for rel in changed_py:
                blob = _run(["git", "-C", str(self.live), "show", f"{self.base}:{rel}"])
                if blob.returncode == 0:
                    dest = with_base / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(blob.stdout, encoding="utf-8")
            base_findings = _pyflakes(self.python, with_base,
                                      [p for p in changed_py if (with_base / p).exists()])
        finally:
            _drop_scratch(with_base, self.round_id)

        new = head_findings - base_findings
        if new:
            return False, f"{len(new)} new pyflakes finding(s): {sorted(new)[:5]}", {
                "new": sorted(new), **cite_data}
        return True, (f"compiled; imports clean; no new pyflakes ({len(head_findings)} "
                      f"pre-existing){cite_note}"), cite_data

    def rung_pyright(self):
        """OBSERVE-ONLY type-check delta over the round's python (#2450).

        `static` asks "does it still import"; this asks "does every caller still
        type-check" — a different question with a failure it can answer and
        `static` cannot: a changed signature and an unchanged caller disagreeing,
        where each file on its own is fine. That is the class #528 named and
        declined (*"judging it is still on the model"*), and the one this gate has
        never covered: D13 (`9595ddc3`) deleted the `env` field from `RunOptions`
        while `eval/run_prefetch_cost_eval.py` went on passing it, and pyright
        reads that break off the caller's own line.

        Observe-only, and not because the check is soft. The tree carries 1,837
        `basic`-mode findings in Lloyd's own 316 files, so the only admissible
        verdict is a delta against the round's base — and a delta is only as
        trustworthy as its rule set, which is still pyright's default because
        cutting it needs a config file this repo does not have (see
        `scripts/automod/typecheck.py`). What decides whether this rung may ever
        refuse a round is its flag rate over real rounds, and that is only
        measurable from the durable record, which is why the record is the
        deliverable here and the block is not. `vet`'s precedent, and #623's.

        Never fails a round: `Gate._rung` records an exception as a FAILED rung,
        so every path out of here returns `ok=True`, including the ones where the
        checker could not run — and those come back as `status="unevaluated"`
        rather than an empty finding list, because "did not run" and "found
        nothing" are different answers and only one of them is clean.
        """
        changed = list(self.report.changed_paths or []) or sorted(
            set(W.changed_paths(self.worktree, self.base)))
        # The base side is a whole checkout, not the changed files alone: a type
        # checker resolves a caller's imports through the modules the round
        # changed, so `rung_static`'s scratch-of-blobs trick would leave every
        # import unresolved and measure the scratch directory instead. Under the
        # round, on disk, removed here — `_scratch_dir`'s docstring is what a
        # computed delete path has actually cost this box.
        base_tree: Path | None = None
        made: Path | None = None
        base_err = ""
        try:
            made = _scratch_dir(self.round_id, "pyright-base")
            shutil.rmtree(made, ignore_errors=True)   # `worktree add` wants it absent
            r = subprocess.run(
                ["git", "-C", str(self.worktree), "worktree", "add", "--detach",
                 "-q", str(made), self.base],
                capture_output=True, text=True, timeout=180, check=False)
            if r.returncode == 0:
                base_tree = made
            else:
                base_err = (r.stderr or r.stdout).strip()[:200]
        except Exception as exc:  # noqa: BLE001 — no base is unevaluated, never red
            base_err = f"{type(exc).__name__}: {exc}"

        try:
            res = TC.check_round(
                base=self.base, worktree=self.worktree, base_tree=base_tree,
                changed=changed, python=self.python, pyright=self.pyright,
                timeout=float(_gate_cfg("pyright_timeout_seconds", 180.0)))
        finally:
            if made is not None and base_tree is not None:
                subprocess.run(["git", "-C", str(made), "worktree", "remove", "--force",
                                str(made)], capture_output=True, timeout=120,
                               check=False)
            if made is not None:
                _drop_scratch(made, self.round_id)

        data: dict = {"pyright": res.to_dict()}
        data["pyright"]["observe_only"] = True
        if base_err and res.status != TC.EVALUATED:
            data["pyright"]["reason"] = (f"{data['pyright'].get('reason') or ''}; "
                                         f"base checkout: {base_err}")[:400]
        if res.status == TC.SKIPPED:
            data["skipped"] = True
            return True, "no python in the diff, so nothing to type-check", data
        if res.status != TC.EVALUATED:
            return True, (f"observe-only: type check UNEVALUATED — "
                          f"{res.reason[:200]}"), data

        if not res.new:
            # The sentence a reviewer needs on a clean round: the checker ran, it
            # saw findings, and every one of them was already there at base. "No
            # findings" would be a claim about the tree, which is not what a delta
            # can honestly say.
            return True, (f"observe-only: no new type findings "
                          f"({res.totals.get('head_findings', 0)} findings over "
                          f"{res.totals.get('files', 0)} file(s), "
                          f"{res.totals.get('base_findings', 0)} pre-existing)"), data
        listed = "; ".join(f"{f['rule']} {f['file']}" for f in res.new[:5])
        more = f" (+{len(res.new) - 5} more)" if len(res.new) > 5 else ""
        return True, (f"observe-only: {len(res.new)} new type finding(s) over "
                      f"{res.totals.get('files', 0)} file(s) in "
                      f"{res.totals.get('seconds', 0)}s — {listed}{more}"), data

    def rung_prose_consumers(self) -> tuple[bool, str, dict]:
        """5. OBSERVE-ONLY durable consumers of the names this round retires.

        `pyright` above resolves the inbound callers of the round's changed
        module-level symbols and stops at the code boundary by construction —
        `typecheck._run_pyright` runs pyright with `cwd=str(tree)` — and the
        `tests` rung deliberately excludes anything that reads the vault
        (`TESTS_MARK_EXPR`). So a rename whose consumers are prose passes every
        rung green: those consumers live in SKILL.md files, in `autonomy/` task
        files that store the command VERBATIM, in backlog items and notes. Three
        times this box has paid for exactly that after landing — #3538 names all
        three: the moved data roots, `CLAUDE.md`'s venv interpreter path where 697
        files named the spelling against a code comment claiming 247, and #407's
        under-reported caller list. This rung greps the durable corpus for what the
        round retired and records the file:line list the graph cannot see.

        Returns True on every path. This is a lookup over a corpus whose class
        measured 11% precision (#882's triage of a prose-cite extractor), so the
        only honest first verdict is a record: hits go into the detail and the
        round event, and the pass that has labelled 20 landed rounds of them
        decides whether anything may ever be refused. A failure of its own
        machinery is a `UNEVALUATED` detail, never a red round — an exception here
        would be `_rung`'s failure path, and a good round must not be refused
        because a report could not be written.
        """
        # Same resolution the `pyright` rung uses — preflight's list when it has
        # one, the worktree's own diff when the rung is driven outside a round.
        # Handing the matcher a different file set than its neighbour had is how a
        # rung starts measuring a different round.
        changed = list(self.report.changed_paths or []) or sorted(
            set(W.changed_paths(self.worktree, self.base)))
        try:
            found = PC.scan_round(worktree=self.worktree, base=self.base,
                                  changed=changed, checkout=LIVE_ROOT)
        except Exception as exc:                                    # noqa: BLE001
            found = PC.ProseConsumerResult(
                status=PC.UNEVALUATED,
                reason=f"scan raised {type(exc).__name__}: {exc}")
        data = found.to_dict()
        data["observe_only"] = True
        return True, PC.detail(found), data

    def rung_frontend(self):
        """Type-check and build the frontend when the diff touches it.

        Two checks, and neither alone is enough. `tsc --noEmit` sees type
        regressions that a bundler happily ships; `vite build` sees what tsc
        does not — a missing asset, an unresolvable import, a plugin that
        rejects the tree. Both run from the worktree against the LIVE tree's
        `node_modules` (636 MB, gitignored, and identical by construction
        because `package.json` and the lockfile are denied paths).

        tsc is judged as a delta, like pyflakes in rung `static`: the tree
        carried three pre-existing errors on the day this rung was written, and
        an absolute bar would have been switched off within the hour. The
        build is absolute — it passes on the live tree today and must keep
        passing.

        There is no probe of the `:5173` dev server, for the reason this
        docstring has always given: that server serves the LIVE tree, so a probe
        of it mid-gate grades a tree the diff is not in. What there IS now is a
        probe of the runtime this build produced — the same output, the tree the
        round wrote — which is the thing a `src` change actually breaks and the
        build cannot see: a component that throws on mount, an import that
        resolves at bundle time and fails at run time, a click path that dies.
        See `scripts/automod/frontend_probe.py`. Observe-only this increment: the
        verdict is recorded on the rung detail and in the ledger row, and never
        turns this rung red, because the false-block rate has to be measured
        before a block is honest (`vet`'s precedent, and #623's grade-only one).
        """
        # One predicate decides this (#3770 clause 3). Before it, this line read
        # `p.startswith("web/")` alone and commit `dc81f046` — which rewrote
        # `chrome-extension/dist/service-worker.js` and touched no `web/` path at all — got
        # "no frontend changed" from the rung that is supposed to look at the frontend.
        # `changed_web` stays the dashboard subset because it is what the observe-only probe
        # walks and what the `changed_web` data key has always named; `changed_fe` is what
        # decides whether this rung runs at all.
        changed_fe = frontend_changed(self.report.changed_paths)
        if not changed_fe:
            return True, "no frontend changed", {"skipped": True,
                                                "reason": "no frontend path"}
        changed_web = [p for p in changed_fe if p.startswith("web/")]
        web = self.worktree / "web"
        live_web = self.live / "web"
        nm = web / "node_modules"
        if not nm.exists():
            if not (live_web / "node_modules" / ".bin" / "vite").exists():
                return False, "live web/node_modules has no vite — run npm install in ~/lloyd/web", {}
            nm.symlink_to(live_web / "node_modules")
        head = _tsc_findings(web)
        base = _tsc_findings(live_web)
        new = head - base
        if new:
            return False, (f"{sum(new.values())} new tsc error(s): "
                           f"{sorted(new)[:4]}"), {"new": sorted(new)}
        # Same rule as `rung_static`: a created directory, never a path read off
        # a subprocess — `vite build --emptyOutDir` on `Path("")` would empty the
        # working directory before the rmtree even ran.
        out_dir = _scratch_dir(self.round_id, "vite-build")
        probe: dict = {}
        try:
            ok, tail = _vite_build(web, out_dir)
            if ok:
                # Probe the output THIS build produced, while it is still on disk.
                # Never :5173 — that dev server serves the live tree (docstring).
                probe = self._frontend_probe(out_dir, changed_web)
        finally:
            _drop_scratch(out_dir, self.round_id)
        if not ok:
            return False, f"vite build failed: {tail}", {}
        tested, vt_tail = _vitest_run(web)
        if tested is False:
            return False, f"vitest failed: {vt_tail}", {"changed_web": changed_web}
        unit = "vitest ok" if tested else f"vitest SKIPPED ({vt_tail})"
        # The admitted bundle's provenance rides INSIDE this rung rather than as a rung of
        # its own (#3770): it costs a build, it is meaningless without a node_modules
        # symlink this rung made, and a new rung name is a new cache key in `gate_cache.json`
        # that every already-cached round would have to pay for once. Its seconds land in the
        # rung detail beside the other frontend timings, which is where a future cost review
        # of the trigger set (#3770's owed note) will look.
        # So the node runs on EVERY frontend round, and the honest price is one vite build per
        # round: a `web/src/App.tsx` diff can stale the shipped panel too, since the panel bundle
        # imports the same `web/src/api.ts` the dashboard does, and the only way to know whether
        # the bytes under `dist/assets/` still agree is to build them. #3770's owed note asked
        # whether that is worth it — 2.57 s and 2.91 s, the store's only two samples — and the
        # wider leg #4171 asks for cannot be measured without paying for it, which is why the
        # leg RECORDS here, `changed` deciding whom it refuses, instead of declining to look.
        c_ok, c_detail, c_data = chrome_bundle_provenance(self.worktree, web,
                                                          self.round_id,
                                                          changed=changed_fe)
        if not c_ok:
            return False, c_detail, c_data
        return True, (f"tsc: no new errors ({sum(head.values())} pre-existing); "
                      f"vite build ok; {unit}; {_fe_probe.summary(probe)}; "
                      f"{_fe_layout.summary(probe.get('layout') or {})}; "
                      f"{len(changed_web)} frontend file(s); {c_detail}"), {
                          "changed_web": changed_web, "changed_frontend": changed_fe,
                          "vitest": tested,
                          "probe": probe,
                          # The node's whole dict, keys and all, not a `skipped`/`reason`
                          # pair invented here and not a `chrome_*` prefix filter either:
                          # the two skip arms answer `{skipped, reason}`, so a prefix filter
                          # would have silently dropped the stated reason for declining from
                          # the ledger row and left only the prose — which is the same
                          # silence, one key deeper, that made the byte counts unreadable.
                          "chrome_build_seconds": c_data.get("chrome_build_seconds"),
                          "chrome_bundle_provenance": {
                              "detail": c_detail, **c_data},
                          **({} if tested else {"vitest_skipped": vt_tail})}

    def _frontend_probe(self, built_dir: Path,
                        changed_web: list[str] | None = None) -> dict:
        """Load the build this rung just produced in a headless browser (#1601).

        The verdict is recorded, never believed enough to block: this is `vet`'s
        observe-only shape, and the false-block rate over ≥20 real landings is the
        thing that has to exist before a block means anything.

        Everything that stops it being OBSERVED is named as a skip and the rung
        still passes — no chromium, no build output, no playwright, a browser that
        cannot start — because a probe whose absence reads as silence would teach
        a future reader to trust the absence (`_vitest_run`'s None-skip is the
        same shape, and #1028's whole ledger is what silence costs). The one
        exception is a real verdict with failing checks: it is a finding, recorded
        with its evidence, and the rung is still green this increment.
        """
        why = _fe_probe.unavailable(built_dir)
        if why:
            return {"skipped": why}
        # Screenshots and the evidence artifact go under the automod state dir
        # (`state.STATE_DIR`), never into the build dir: the rung `rmtree`s that in
        # its own `finally`, so a capture written there is gone before anything
        # reads it, and a record naming a deleted path is worse than one that
        # admits there is none (#721: a block must carry evidence a fresh session
        # can open). `gate.json` is copied at landing and then dies with the
        # worktree, so the artifact file is what survives beside the ledger.
        shots = S.STATE_DIR / "frontend_probe"
        # The frozen dashboard, not an empty `/api/` (#2327). Without it the page
        # boots into `Dashboard unavailable:` — three console errors, none of them
        # the round's — and `maybe_advance` below refuses to store a baseline
        # because `advanced=bool(verdict.get("ok"))` was never true. The layout leg
        # underneath this call fingerprints a stub-served page (`frontend_layout
        # ._served`), so the two checks beside each other were reading two different
        # documents. One object, passed to both, is what says they still are —
        # pinned by `test_the_rungs_load_probe_is_handed_the_legs_own_frozen_fixture`.
        verdict = _fe_probe.run(built_dir, shots_dir=shots,
                               api_stub=_layout_fixture.API_STUB)
        if not verdict.get("ok") and not verdict.get("skipped"):
            verdict["artifact"] = str(_fe_probe.write_artifact(self.round_id, verdict))
        # The layout leg (#2130), record-only like the probe above and for the same
        # reason: the probe's own canary measures its channel as blind to a
        # stylesheet that loads and matches nothing, so a change to one component
        # that visibly breaks ANOTHER reaches no other check in this rung. Its
        # checks are reported and never gate — promotion needs the 10-landing
        # false-fire number owed on #2130 first. The leg crashing is reported as a
        # skipped capture rather than reaching the rung's own except, which would
        # otherwise make a layout tooling failure a frontend failure and block on
        # layout by the back door.
        try:
            layout = _fe_layout.run(
                built_dir, changed_paths=list(changed_web or []),
                source_root=self.worktree / "web", shots_dir=shots,
                round_id=self.round_id, baseline=_fe_layout.load_baseline())
        except Exception as exc:                          # noqa: BLE001
            layout = {"captured": False, "baseline": "crashed", "checks": [],
                      "no_verdict": [], "widths": [], "sections_compared": 0,
                      "fingerprint": None,
                      "skipped": f"the leg raised {exc.__class__.__name__}: "
                                 f"{str(exc)[:160]}"}
        verdict["layout"] = _fe_layout.without_fingerprint(layout)
        # `maybe_advance` says "stored" on success; the field is the REASON the
        # baseline was held, so the one outcome it did not hold gets an empty
        # string and a reader of the ledger never has to know the sentinel.
        _held = _fe_layout.maybe_advance(layout, advanced=bool(verdict.get("ok")),
                                         round_id=self.round_id)
        verdict["layout"]["baseline_held"] = "" if _held == "stored" else _held
        verdict["layout"]["artifact"] = str(
            _fe_layout.write_artifact(self.round_id, verdict["layout"]))
        return verdict

    # Files whose edit changes what the model is *told*, rather than what the
    # code does. A behavioural regression here passes every other rung: the
    # tests are green, tsc is clean, the canary boots, and the model has
    # quietly stopped reaching for `http_search`.
    #
    # `app/prompt_surface.py` is here because it is the definition site of the
    # contract's shape, not a renderer of it: `GATE_HEADS`, `LOAD_BEARING`, the
    # three ratios and `MEMORY_CEILINGS` all live there (#1758). Raising
    # `GATE_STACK_CEILING` or dropping a `LOAD_BEARING` entry changes what the
    # identity file is allowed to look like while leaving the identity file
    # itself untouched, so the vault trigger would not fire either — and
    # `tests/test_prompt_surface_budget.py` IMPORTS these constants rather than
    # restating them, so the `tests` rung agrees with whatever the round set.
    # Which paths belong here is a property over an open set of modules, so a
    # hand-kept tuple cannot close it alone: `tests/test_prompt_surface_coverage.py`
    # derives every module that assigns one of those invariant names at module
    # level and fails if any of them is unlisted here.
    PROMPT_SURFACE_PATHS = (
        "app/prompt_builder.py", "app/prefetch.py", "app/prompt_surface.py",
    )
    PROMPT_SURFACE_VAULT = ("SOUL.md", "MEMORY.md", "USER.md")

    def _touches_prompt_surface(self) -> bool:
        for path in self.report.changed_paths:
            base = path.rsplit("/", 1)[-1]
            if path in self.PROMPT_SURFACE_PATHS or base in self.PROMPT_SURFACE_PATHS:
                return True
            if base in self.PROMPT_SURFACE_VAULT:
                return True
        return False

    def rung_prompt_surface(self):
        """Scored behavioural check, but only when the prompt surface moved.

        Its job is to measure the candidate: the round's own tool-choice eval, on
        the prompt the round built. Both halves are load-bearing — a run of the
        shipped prompt is a canary about the shipped tree, and it was, until
        #1790 moved the launch into the worktree. `architecture/measurement.md`
        §Which measurement stands between a round and landing says the same thing
        and is pinned to this method by `tests/test_automod_doc_claims.py`.

        This used to be four commands in the autocode prompt, and that placed
        it exactly wrong. The model ran it from inside its own turn, against
        the live engine, while its own 150k-token round was the other tenant —
        20 primary queries beside the round's own iterations, twice, evicting
        the round's prefix both times. The 2026-09-11 sessions show 0.14-0.85M
        tokens of re-prefill each and this is part of why.

        As a rung it runs while the model is idle in `automod_gate_wait`,
        which is the one window in a round when nothing else of its own is on
        the engine.

        Exit codes come from the runner, not from a copy of its contract here:
        `compare_tool_choice.py` exits 0 pass / 1 regression / 2 nothing to
        compare against, and #875's kept branch adds a 3. Anything non-zero
        fails the rung and the message quotes what it said.
        """
        if not self._touches_prompt_surface():
            return True, "no prompt-surface path in the diff", {"skipped": True,
                                                                "reason": "not touched"}
        # Labelled by item where the round has one. `--label item377` reads
        # back as the run that judged item 377, months later, in a directory
        # of bare timestamps; the round id is the fallback.
        label = f"item{self.item_id}" if self.item_id else f"gate-{self.round_id}"
        # From the WORKTREE, because that is what decides which `app/` the eval
        # imports: the script path is relative, and
        # `eval/run_tool_choice_eval.py:62-64` roots `sys.path` at the tree the
        # script itself resolves into, ahead of the worktree `PYTHONPATH`
        # `_child_env` sets. Run from the live tree it scored the shipped prompt
        # for any prompt-surface diff — a canary wearing a gate's clothes (#1790).
        # Why it was pinned to the live tree for so long: the layout
        # `6426668b` replaced on 2026-09-22, when SM_20260908_165950 lost a
        # baseline written inside a worktree. Runtime data has been outside every
        # tree since, and `_child_env(live_data=True)` names the live data root,
        # so the record still lands where the comparator will find it after the
        # round is deleted — see
        # `tests/test_gate_prompt_surface_rung.py::test_the_live_data_root_is_named_so_the_baseline_outlives_the_round`.
        run = _run([str(self.python), "eval/run_tool_choice_eval.py",
                    "--label", label],
                   cwd=self.worktree, env=self._child_env(live_data=True),
                   timeout=1800)
        if run.returncode != 0:
            tail = "\n".join((run.stdout + run.stderr).strip().splitlines()[-15:])
            return False, f"tool-choice eval failed to run: {tail}", {"label": label}
        cmp_ = _run([str(self.python), "eval/compare_tool_choice.py",
                     "--label", label],
                    cwd=self.worktree, env=self._child_env(live_data=True),
                    timeout=600)
        text = (cmp_.stdout + cmp_.stderr).strip()
        tail = "\n".join(text.splitlines()[-15:])
        data = {"label": label, "compare_exit": cmp_.returncode}
        if cmp_.returncode != 0:
            # Name every code the live script can return. #875 added exit 3, and
            # a round handed an unlabelled "exit 3" reads it as just another
            # regression -- which is the one verdict it is trained to argue
            # past. Exit 3 is not an argument to be had: the control rows moved,
            # the comparison certified nothing, and both sides must be re-run.
            # This rung is the only surface where a round reads these codes now
            # (the copy #875's first round found in workers/sources/autocode.py
            # is gone, its prompt no longer mentions the eval at all).
            return False, (
                f"tool-choice comparison exit {cmp_.returncode} "
                f"(0=pass, 1=regression of the change, 2=nothing to compare "
                f"against which is not a pass, 3=INSTRUMENT FAILURE: the control "
                f"set moved so this comparison certified nothing; re-run both "
                f"sides, this is not a regression to argue past): {tail}"), data
        return True, f"tool-choice eval: no regression. {tail[-300:]}", data

    def _tests_delta_only(self) -> list[str] | None:
        """Test files to re-run instead of the whole suite, or None.

        `tests` is never reused bare: a cached pass says the suite was green
        at an earlier commit, and any code change since could have broken
        anything. But a delta that is ONLY test files — and no `conftest.py`
        and no `tests/_*.py` helper, either of which changes how every other
        test runs — can be answered by running those files.

        The floors (`PYTEST_MIN_COLLECTED`, `PYTEST_MIN_PASSED`) do not apply
        to a partial run and are skipped; the removed-files check still runs,
        because deleting the test that was failing is the failure mode those
        floors exist for.
        """
        entry = self._reuse_load().get("tests")
        if not isinstance(entry, dict) or not _gate_cfg("reuse_rungs", True):
            return None
        if str(entry.get("base") or "") != self.base:
            return None
        max_age = float(_gate_cfg("reuse_max_age_s", self.REUSE_MAX_AGE_S))
        if time.time() - float(entry.get("ts") or 0) > max_age:
            return None
        old_head = str(entry.get("head") or "")
        head = W.head(self.worktree) or self.report.head or ""
        if not old_head or not head or old_head == head:
            return None
        if _run(["git", "merge-base", "--is-ancestor", old_head, head],
                cwd=self.worktree, timeout=30).returncode != 0:
            return None
        delta = [p for p in _run(
            ["git", "diff", "--name-only", "--no-renames", f"{old_head}..{head}"],
            cwd=self.worktree, timeout=60).stdout.splitlines() if p.strip()]
        if not delta:
            return None
        files = []
        for rel in delta:
            if not TP.is_test_file(rel, self.worktree):
                return None                       # any code path: full run
            base = rel.rsplit("/", 1)[-1]
            if base == "conftest.py" or base.startswith("_"):
                return None                       # changes how everything runs
            if not base.startswith("test_"):
                # A shared helper under a test tree (`tests/dashboard_pins.py`,
                # `tests/degradation/runner.py`): every importer runs differently,
                # and re-running the helper alone asks none of them (finding 9).
                return None
            files.append(rel)
        if files and _delta_has_dependents(self, files):
            return None                           # another test imports or names it
        return files or None

    # A parallel failure naming more files than this is not something a re-run can
    # adjudicate: it is either a broken tree or a machine-wide break, and #3205
    # refuses the re-run by name (`WHOLE_SUITE_RERUN_REFUSED`) instead of re-asking
    # the whole suite serially. `scripts/automod/vault_guards.py` reads this off the
    # CLASS, so it stays a class attribute at that name whatever the branch does.
    PARALLEL_RETRY_MAX_FILES = 40

    # The ceiling on one serial pytest call made by `_run_suite` — the per-file
    # re-runs, and the whole-suite serial run taken when xdist cannot be imported.
    # Named rather than left a literal because #3205's whole-suite re-run died
    # inside exactly this many seconds three times, and the number has to be
    # quotable from the reason that now refuses. The value is UNCHANGED, and so is
    # the bound above: at 3 deaths in the 12 days to 2026-10-23, neither a longer
    # ceiling nor a wider bound buys a ~1 h+ rung. Raising either would let a
    # whole-suite serial re-run become reachable again, and the ledger holds no
    # green whole-suite serial run anywhere to justify one (the two 1800-literals
    # for unrelated `cp`/pip steps further down are not this ceiling).
    SERIAL_RERUN_CEILING_S = 1800

    # The word the ledger row of a refused re-run carries. `_rung` copies it onto the
    # durable `gate` event and `backlog.implement_outcomes` reads it through
    # `externally_blocked_rounds`, which is what makes the round's verdict `external`
    # (retry the same item, attempt unspent) instead of `spent`. It has to be a fixed
    # token because the human sentence beside it carries a file list, and a health
    # report that counts these apart from diff failures cannot match on prose.
    WHOLE_SUITE_RERUN_REFUSED = "whole-suite serial re-run refused"

    def _test_workers(self) -> tuple[int, str]:
        """`(workers, why_serial)` for a FULL run of the suite.

        `automod.gate.test_workers`, and only when the venv this gate runs
        tests with can import `xdist` — a candidate venv built by the `venv`
        rung, a fresh clone before `pip install`, and a box where nobody
        installed it must all still gate, serially, and say why.
        """
        try:
            n = int(_gate_cfg("test_workers", 1) or 1)
        except (TypeError, ValueError):
            n = 1
        if n <= 1:
            return 1, ""
        probe = _run([str(self.python), "-c", "import xdist"], cwd=self.worktree,
                     env=self._child_env(), timeout=60)
        if probe.returncode != 0:
            return 1, "pytest-xdist is not importable in the gate's venv"
        return n, ""

    def _refused_whole_suite_rerun(self, files: list[str],
                                   node_ids: list[str]) -> dict:
        """Why this parallel failure gets no serial whole-suite re-run (#3205).

        Two arms reach it, and the reason names which, because the two mean
        different things to whoever reads the row:

        * **more than `PARALLEL_RETRY_MAX_FILES` files** — that may be a broken
          tree, which is the candidate's problem, or a box that broke mid-run,
          which is not, and the re-run could not tell them apart. #2943's dead
          parallel arm named 94 distinct files.
        * **no file named at all** — a crashed worker prints no `FAILED` line and
          a run whose every retry token was refused prints only the ones the parser
          could not trust (`dropped_retry_tokens`, #2999). Either way there is no
          per-file re-run to make, and this arm used to answer with a whole-suite
          re-run too.

        `external_blocker` is set here and nowhere else on this rung. The
        2026-09-24 ruling in `backlog.py` stopped the tests rung flagging at all
        because a red tree carrying the flag re-offered and killed 157 rounds in
        a week; a base-reproducing failure still reaches
        `pre_existing_failures`/`flaky_node_ids` and PASSES with no flag, and this
        path does not change that. What it reports instead is a rung that never
        judged the candidate — the one case the flag was built for — and
        `EXTERNAL_RETRY_CAP` bounds what a wrong guess about which case it is can
        cost. The price of answering in seconds instead of an hour is that this
        returns BEFORE the base probe, so a >40-file failure whose nodes would all
        have reproduced at base arrives here rather than at the 2026-09-24 red-tree
        PASS; `EXTERNAL_RETRY_CAP` is what stops that turning into the 157-round
        re-offer again. Recorded on #3205 as scope this round did not take.
        """
        bound = self.PARALLEL_RETRY_MAX_FILES
        if not files:
            why = ("the parallel run named no runnable test file, so there is no "
                   "per-file re-run to make. ")
        else:
            why = (f"{len(files)} test files failed under parallel load, over the "
                   f"{bound}-file bound of what a serial re-run can adjudicate. ")
        # Under `_rung`'s 500-char event cap ON PURPOSE, measured at 490 for the
        # 41-file arm and 471 for the no-file arm: `detail[:500]` is the whole of
        # what the ledger keeps, and #2726 is the round whose verdict lost the
        # clause naming the blamed tests because a bulk list arrived first in a
        # longer sentence. The 602-run parallel baseline (373.8-1641.4 s, median
        # 562.7 s) and the file names themselves live in `data` and in
        # `_refused_whole_suite_rerun`'s docstring, where a reader goes for them.
        return {
            "reason": self.WHOLE_SUITE_RERUN_REFUSED,
            "detail": (
                f"{self.WHOLE_SUITE_RERUN_REFUSED}: {why}The re-run was NOT run: a "
                f"whole-suite serial pass is strictly slower than the run that just "
                f"failed, so inside the {self.SERIAL_RERUN_CEILING_S} s ceiling its "
                f"only reachable outcome was TimeoutExpired — how "
                f"SM_20261011_205100, SM_20261016_000549 and SM_20261018_034937 each "
                f"spent an item's attempt. Unjudged, not failing: re-gate on a quiet "
                f"box. File list in this rung's data."),
            "data": {
                "whole_suite_rerun_refused": True,
                "serial_rerun": "refused",
                "parallel_failing_files": files[:self.EVENT_ID_CAP],
                "parallel_failing_files_total": len(files),
                "parallel_failing_nodes_total": len(node_ids),
                "bound": bound,
                "ceiling_s": self.SERIAL_RERUN_CEILING_S,
                "external_blocker": True,
            },
        }

    def _junit_dir(self) -> Path:
        """Where this round's per-invocation junit reports live (#4548).

        OUTSIDE the worktree, on purpose: a report written into the tree would be a
        new untracked path for `preflight`'s scope check and a new entry in
        `W.changed_paths` for the very lineage rule that reads it. The round dir is
        already where `gate.json`, the base-probe bodies and the rung cache live, and
        it dies with the worktree — which is why the FIGURES are copied onto the
        durable event instead of being left here.
        """
        return W.round_dir(self.round_id) / "gate-state" / "junit"

    def _junit_args(self, label: str) -> list[str]:
        """`--junitxml` for ONE pytest invocation, at a path no other invocation gets.

        Every invocation the rung starts needs its own file: the parallel full run,
        each per-file serial re-run and the delta-only partial run each describe a
        DIFFERENT set of nodes, and `predating_evidence` folds them in the order they
        happened so a node that failed under load and passed serially carries the
        serial verdict — the same reading `_tests_pass` already gives
        `parallel_only_failures`. Two invocations sharing one path would silently
        overwrite each other, and the loser's nodes would then read as absent.

        `-o junit_family=xunit1` is not cosmetic. pytest's default `xunit2` family
        filters the `file` attribute out of `<testcase>` entirely (its `_params` in
        `_pytest/junitxml.py` keeps only `classname` and `name`), and `file` is how a
        node is attributed to the test file that predates it. `xunit1` writes `file`
        and `module` beside the same `classname`.

        Returns [] when the directory cannot be written. That is a hole in the
        evidence, not a reason to fail the run: `predating_evidence` reads a missing
        report as `unevaluated`, never as a clean suite.
        """
        self._junit_seq = int(getattr(self, "_junit_seq", 0)) + 1
        safe = "".join(c if (c.isalnum() or c in "-._") else "_" for c in label)[:60]
        path = self._junit_dir() / f"{self._junit_seq:02d}-{safe}.xml"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                path.unlink()
        except OSError as exc:
            print(f"[warn] no place to write the junit report for {safe}: {exc}")
            return []
        self.junit_reports = list(getattr(self, "junit_reports", [])) + [path]
        # `--junitxml=<path>` as ONE argument, the shape the clause names, and
        # `junit_family=xunit1` pinned in the same argv rather than trusted to the
        # ini: the two families put the path in different attributes, and an ini edit
        # by a later round would silently change what this parser reads.
        return [f"--junitxml={path}", "-o", "junit_family=xunit1"]

    def _run_finding_proofs(self, findings: list[dict], grade_root: Path | None = None) -> list[dict]:
        """Run at most three finding proofs in the graded tree (#5112).

        `grade_root` is the tree the grader parsed against — the detached
        snapshot when one was taken, else `self.worktree`. Proofs MUST run in
        that same tree: a proof that passes in `self.worktree` but fails in
        `grade_root` (or vice versa) proves nothing about the graded diff,
        and a finding demoted on a proof run in the wrong tree is a false
        refusal. This is proof execution only. It never reads or mutates the
        tests rung.
        """
        import shlex
        import subprocess
        from scripts.automod import review as RV

        root = grade_root if grade_root is not None else self.worktree
        outcomes: list[dict] = []
        execution_count = 0
        for finding in findings:
            outcome = {"finding": finding, "executed": False,
                       "cwd": str(root), "grade_root": str(root),
                       "worktree": str(self.worktree)}
            proof = finding.get("proof")
            reason = ""
            if not isinstance(proof, dict):
                reason = "proof missing"
            elif execution_count >= RV.PROOF_EXECUTION_CAP:
                reason = "proof execution cap exceeded (3 findings)"
            else:
                execution_count += 1
                kind = proof.get("kind")
                ref = str(proof.get("ref") or "")
                if kind not in {"test", "command"} or not ref or proof.get("expects") != "fail":
                    reason = "proof metadata invalid"
                else:
                    if kind == "test":
                        command = [str(self.python), "-m", "pytest", "-q", ref]
                    else:
                        command = shlex.split(ref)
                        if not command:
                            reason = "command proof is empty"
                    if not reason:
                        env = self._child_env(isolate_home=True)
                        env["PYTHONPATH"] = str(root)
                        try:
                            completed = subprocess.run(
                                command, cwd=root, env=env,
                                capture_output=True, text=True, timeout=RV.PROOF_TIMEOUT_S)
                            outcome.update(executed=True, returncode=completed.returncode,
                                           status="failed_as_expected" if completed.returncode else "passed_unexpectedly",
                                           stdout=completed.stdout[-2000:], stderr=completed.stderr[-2000:])
                            if completed.returncode == 0:
                                reason = "proof passed; expected failure"
                        except subprocess.TimeoutExpired:
                            outcome.update(executed=True, status="timed_out")
                            reason = "proof timed out"
                        except OSError as exc:
                            outcome.update(executed=True, status="unexecutable",
                                           error=str(exc)[:500])
                            reason = f"proof could not execute: {exc}"
            if finding.get("severity") == "blocking" and reason:
                finding["severity"] = "advisory"
                finding["proof_demotion_reason"] = reason
            outcome["status"] = outcome.get("status") or "unexecuted"
            outcome["demotion_reason"] = reason
            outcomes.append(outcome)
        return outcomes

    def _pytest_command(self, targets: list[str], *, serial: bool) -> list[str]:
        """The exact interpreter/PYTHONPATH invocation shared by suite and proofs."""
        import os
        if serial:
            return [str(self.python), "-m", "pytest", "-p", "no:xdist", *targets]
        env = os.environ.copy()
        env["PYTHONPATH"] = str(self.worktree) + os.pathsep + env.get("PYTHONPATH", "")
        return [str(self.python), "-m", "pytest", *targets]

    def _run_suite(self, only: list[str] | None):
        """Run pytest for the `tests` rung: `(completed, text, counts)`.

        **The whole suite runs in parallel; a failure is re-asked serially
        before it is believed.** The suite grew from ~4,900 tests to ~5,900 in
        the week to 2026-09-18 and its serial run from 153 s to ~600 s, on a
        32-core box, holding `gate-tests.lock` the whole time — so at depth 2
        the second gate waited another 400–470 s, and the gate outgrew the
        turn that has to wait for it (automod.md §3.2g). Eight `xdist` workers
        run it in ~76 s.

        What parallelism costs is load: a test that asserts a latency budget
        can lose it. The first trial did exactly that —
        `test_edit_diagnostics::test_a_cross_file_break_names_its_caller`
        asserts the blast-radius rail answers inside its 90 ms budget, and
        under eight workers it did not. That is a fact about the box during
        the run, not about the candidate. So every file with a failure is run
        again, serially, and THAT run is the verdict: it passes, the rung
        passes and `parallel_only_failures` names what flinched (so a flaky
        test is a number, not a mystery); it fails, and the failure is judged
        exactly as a serial run's always was — by the serial run's own node
        ids, through the same base probe. A parallel failure that names no file
        (a crashed worker, a timeout, every retry token dropped) or names more
        than `PARALLEL_RETRY_MAX_FILES` files gets NO re-run at all: the
        whole-suite serial re-run it used to make has never finished inside
        `SERIAL_RERUN_CEILING_S`, and the rung refuses it by name
        (`WHOLE_SUITE_RERUN_REFUSED`, #3205) rather than spend an hour learning
        nothing. See `_refused_whole_suite_rerun`.

        `--dist loadfile`: one file's tests stay on one worker, in order, so
        module-scoped fixtures (a booted uvicorn, a temp repo) are built once
        per file as they always were. A partial run — the changed test files
        a re-gate gets — is seconds long and stays serial.
        """
        base_cmd = [str(self.python), "-m", "pytest", "-q", "-m", TESTS_MARK_EXPR]
        env = self._child_env(isolate_home=True)
        # #1691: this worktree is the one place the frontend dependencies were
        # GUARANTEED — `rung_frontend` symlinks `web/node_modules` in for a round
        # that touched `web/`. Declaring that lets `tests/dashboard_pins.py` fail a
        # run whose dashboard pins did not execute, while a worktree with no
        # node_modules (every non-frontend round, and every reviewer's snapshot)
        # keeps its skips. The check is the real binary, not the directory: a
        # symlink whose target vanished declares nothing.
        if (self.worktree / "web" / "node_modules" / ".bin" / "vite").exists():
            env[FRONTEND_PINS_ENV] = "1"

        def serial(extra: list[str], label: str = "serial", timeout: float | None = None):
            # `SERIAL_RERUN_CEILING_S` is the same 1800 seconds it was as a
            # literal: #3205 named the ceiling so the refusal could quote it, and
            # moved nothing. Since #3205 the empty-argument form of this call —
            # the whole suite, no file list — is reached only from the xdist-absent
            # arm above; the retry branch that used to make it is the one that now
            # refuses. `test_..._never_asks_for_the_whole_suite` holds that line.
            done = _run(base_cmd + self._junit_args(label) + list(extra),
                        cwd=self.worktree, env=env,
                        timeout=timeout or self.SERIAL_RERUN_CEILING_S)
            out = done.stdout + done.stderr
            return done, out, _parse_pytest_summary(out)

        workers, why_serial = (1, "") if only else self._test_workers()
        if workers <= 1:
            r, text, counts = serial(list(only or []),
                                     "partial-run" if only else "serial-whole")
            counts["workers"] = 1
            if why_serial:
                counts["parallel_unavailable"] = why_serial
            return r, text, counts

        # `_suite_timeout()`: the 1800 s literal, made configurable and derived from
        # recent holds (2026-12-24); a timeout here is `suite_infra`, raised to the
        # queue wrapper (`_tests_under_queue`), never the round's failure.
        r = _run(base_cmd + self._junit_args("parallel-full")
                 + ["-n", str(workers), "--dist", "loadfile"],
                 cwd=self.worktree, env=env, timeout=_suite_timeout(self))
        text = r.stdout + r.stderr
        counts = _parse_pytest_summary(text)
        counts["workers"] = workers
        if r.returncode == 0:
            return r, text, counts
        node_ids, refused = _split_node_ids(text, self.worktree)
        if refused:
            # Readable in the report rather than gone: a token the parser refused is
            # the only artefact this class of failure leaves (#2999).
            counts["dropped_retry_tokens"] = refused
        files = sorted({nid.split("::", 1)[0] for nid in node_ids})
        if not files or len(files) > self.PARALLEL_RETRY_MAX_FILES:
            # Both arms of this condition used to answer with the whole suite run
            # again, serially and with no `-n` — and that call has never once
            # finished. It is strictly slower than the parallel run that just
            # failed (602 green parallel full runs: median 562.7 s, min 373.8 s),
            # so inside SERIAL_RERUN_CEILING_S below its only reachable outcome is
            # TimeoutExpired: a few hundred seconds of parallel plus 1800 s of
            # nothing. `_rung`'s exception handler then turns the rung into
            # "TimeoutExpired: Command '[…pytest -q -m …]' timed out after 1800
            # seconds" with an EMPTY data dict — no new_failures, no base probe, no
            # external_blocker — so a machine-wide condition was recorded as a red
            # diff, which is what spent the attempts of #2584 (SM_20261011_205100,
            # rung 2147.23 s), #2794 (SM_20261016_000549, 2159.34 s) and #2943
            # (SM_20261018_034937, 2084.27 s). Refusing is the honest verdict: this
            # rung did not judge the candidate, and it now says in one word plus a
            # file list which of the two arms fired.
            counts["serial_rerun"] = "refused"
            counts["serial_rerun_refused"] = self._refused_whole_suite_rerun(
                files, node_ids)
            # returncode 1 with no process behind it: the parallel run is what
            # failed, and its output is carried so nothing downstream reads an
            # empty stdout as "pytest printed nothing".
            return subprocess.CompletedProcess(base_cmd, 1, text, ""), text, counts
        if r.returncode != 1:
            # Only exit 1 ("tests failed") takes the serial re-ask (finding 10). An
            # interrupted (2), internal-error (3) or usage-error (4) session that
            # still printed FAILED lines did not finish, and a re-ask of just those
            # nodes would launder the unrun rest to green. Its named nodes go to the
            # base probe and the reconfirm unlaundered.
            counts["serial_rerun"] = f"skipped: pytest exit {r.returncode}"
            counts["reask_red_nodes"] = list(node_ids)
            return r, text, counts
        # Red set first (finding 1): a node already recorded as failing at this exact
        # base is not the round's and needs no serial re-ask to say so; it goes to
        # `_tests_failed` red, where `_base_failures` answers it from the same cache.
        known = _fresh_red_set_nodes(self)
        pre = [n for n in node_ids if n in known]
        ask = [n for n in node_ids if n not in known]
        # One wall budget over this re-ask and the reconfirm repeats after the base
        # probe (`_tests_failed`): before, every re-asked FILE had its own 1800 s.
        self._reask_deadline = time.time() + _reask_budget()

        # One pytest invocation PER FILE, by node id within it (`_reask_by_node`). One
        # argv holding every file is the shape #2999 died on: pytest validates every
        # argument before it collects a single test, so one unrunnable entry exited 4
        # and the real failure beside it never received a verdict. Each re-run gets a
        # junit report of its own (`_junit_args` numbers them).
        res = _reask_by_node(ask, lambda targets, label, to: serial(list(targets), label, to),
                             self._reask_deadline)
        runs = res["runs"]
        text2 = "\n".join(t for _f, _r, t, _c in runs)
        counts2 = _merge_pytest_counts([c for _f, _r, _t, c in runs])
        named = set(_failed_node_ids(text2, self.worktree))
        stuck = set(res["timed_out"]) | set(res["no_verdict"])
        stuck_nodes = [n for n in ask if n.split("::", 1)[0] in stuck]
        still = sorted(named | {n for n in ask if n.split("::", 1)[0] in stuck} | set(pre))
        counts["serial_retry_files"] = sorted({n.split("::", 1)[0] for n in ask})
        counts["serial_rerun"] = "by node"
        if pre:
            counts["red_set_preexisting"] = pre
        if res["whole_file"]:
            counts["serial_retry_whole_file"] = res["whole_file"]
        if res["no_verdict"]:
            counts["serial_retry_no_verdict"] = res["no_verdict"]
        if res["timed_out"]:
            counts["serial_retry_timed_out"] = res["timed_out"]
        if not still:
            # Every failure passed its serial re-ask. Before calling that green, the
            # parallel session must have run about as many tests as it usually does
            # (finding 10): a session that died early printing one FAILED line would
            # otherwise be laundered to green by re-asking only that line.
            median = _pytest_base_median("collected", self.round_id)
            if median and counts["collected"] < EARLY_END_FRACTION * median:
                counts["serial_rerun_refused"] = _early_end_refusal(
                    counts["collected"], median, node_ids)
                return subprocess.CompletedProcess(base_cmd, 1, text, ""), text, counts
            counts["passed"] += counts["failed"] + counts["errors"]
            counts["failed"] = counts["errors"] = 0
            counts["parallel_only_failures"] = node_ids
            return subprocess.CompletedProcess(r.args, 0, r.stdout, r.stderr), text, counts
        # Real. The serial runs name the failures; nodes not re-asked (red set) or
        # whose re-ask ran out of budget stay red on the parallel run's word. The
        # counts stay the whole suite's.
        failed_now = counts2["failed"] + len(pre) + len(stuck_nodes)
        counts["passed"] += max(0, counts["failed"] + counts["errors"]
                                - failed_now - counts2["errors"])
        counts["failed"], counts["errors"] = failed_now, counts2["errors"]
        counts["parallel_only_failures"] = [n for n in node_ids if n not in set(still)]
        counts["reask_red_nodes"] = still
        # The serial bodies first (the excerpt store takes the first block per node),
        # then the parallel run's, for the nodes that were not re-asked.
        out = text2 + (("\n" + text) if (pre or stuck_nodes) else "")
        return subprocess.CompletedProcess(base_cmd, 1, out, ""), out, counts

    def rung_tests(self, only: list[str] | None = None):
        # `-m "not live_vault"`: this rung judges the CANDIDATE, and a test that
        # reads the live `~/obsidian` vault judges whatever last wrote to it.
        # An hourly autoresearch promotion or a nightly reflection job can move
        # `SOUL.md` between one round and the next, so a live-vault assertion on
        # a hard rung fails the next author for the previous writer's change —
        # the `data/tool_overrides.yaml` shape that aborted three rounds in
        # fifteen hours on 2026-09-07, where the only drain the backlog had was
        # blocked by a test asserting something no diff under test controlled.
        # Those invariants are enforced where the writes happen instead:
        # `vault_round.validate` and `autoresearch.promote` both call
        # `prompt_surface.check_contract` before committing.
        only = only if only is not None else self._tests_delta_only()
        r, text, counts = self._run_suite(only)
        if r.returncode == 0:
            # A green suite has no failure-attribution pytest still to run. Release
            # the machine lock before verdict and red-tree bookkeeping so those
            # phases no longer hold it; a red run keeps the existing serialization
            # because `_tests_failed` probes at base and reconfirms nodes with pytest.
            lock = getattr(self, "_tests_lock", None)
            if lock is not None:
                lock.release()
                self._tests_lock = None
        # The refusal is a VERDICT, not a measurement, so it must not ride into
        # `counts`: `_tests_verdict` interpolates that dict into the rung's detail
        # prose, and a dict holding a 41-entry file list is exactly the bulk that
        # made #2726's verdict name eight flakes and no blamed node. Popped here, at
        # the one place that knows it exists, and passed as its own argument.
        refused = counts.pop("serial_rerun_refused", None)
        # The nodes still red after the by-node re-ask (or unlaundered after a
        # non-1 exit), named explicitly: the text now carries serial bodies AND,
        # for red-set nodes, the parallel run's, so it is no longer the list.
        judge = counts.pop("reask_red_nodes", None)
        if r.returncode != 0:
            return self._tests_failed(text, counts, only,
                                      whole_suite_rerun_refused=refused,
                                      **({"node_ids": judge} if judge is not None else {}))
        ok, detail, data = self._tests_pass(counts, only, {})
        if ok and not only:
            # A full green run: the proof the red-tree bookkeeping waits for.
            # Both halves are wholly guarded — a cache or a backlog write is
            # never the gate's verdict.
            try:
                S.write_red_set(self.base, [], by=self.round_id, merge=False)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] could not record the green red set: {exc}")
            healed = self._close_healed_red_tree()
            if healed:
                data["red_tree_closed"] = healed
        return ok, detail, data

    def _predating_ruling(self, counts: dict, only: list[str] | None) -> tuple[str, str]:
        """Grade this run on the tests that PREDATE it (#4548): `(refusal, note)`.

        Returns the blame line when the rung must refuse ("" when it must not) and
        the clause that rides onto the verdict sentence either way. The figures are
        written into `counts`, which is the dict every caller returns — so they reach
        the rung's `data`, this round's `gate.json`, and the durable event copy, on a
        pass and on a refusal alike.

        **What refuses, on a FULL run.** A node in a test file this round did not
        touch that was NOT unexercised the last time the whole suite ran: it skipped,
        xfailed, or vanished from the report, and the newest green full run on record
        has no such node in its predating-loss set. That is a hole this round dug in
        evidence it did not write — which is the whole thing the rung was blind to.

        **What does not refuse.** A predating node that was already not running when
        this round started. The suite of 2026-11-24 leaves ~40 skips and 3 xfails in
        files nobody is touching (missing chromium, a worktree with no
        `web/node_modules`, `live_desktop` without a display), which is exactly the
        population `PYTEST_MAX_SKIPPED` and its 14-node headroom were sized for; a
        rule that refused on those would refuse every round and blame the diff for
        the box. Same posture as the base probe: a break this round did not make is
        not this round's.

        **When there is no baseline to compare against** — every report written
        before this landed, or one whose id list was capped — the differential is not
        applied and the run is instead held to the rung's OWN derived skip ceiling,
        `max(PYTEST_MAX_SKIPPED, median + headroom)`, on the reasoning that a round
        may not leave more predating nodes unexercised than the rung already allows
        the suite to skip. That rail is named in the note, so the reader sees which
        of the two rules graded the run. `predating_evidence` never returns `clean`
        without having read a whole report, so a missing or truncated artifact still
        says `unevaluated` here.

        **On a partial run** (`_tests_delta_only`) nothing about the predating suite
        was re-exercised, so nothing is refused and nothing is claimed: the figures
        are carried from the full run this rung is reusing and the note names which
        run they came from. A carried figure that is not labelled is a lie about
        freshness, which is the failure mode #4548's own risk section names.
        """
        if only:
            return self._predating_carried(counts, only)
        reports = list(getattr(self, "junit_reports", []) or [])
        # The floor is loaded BEFORE the report is read because the report is read
        # partly FOR it: `watch` asks `predating_evidence` to echo back what became of
        # each forbidden node, which is the only way this run can tell "that node ran
        # and passed, so the ban can be retired" from "that node is nowhere in the
        # report", and the second one is not a reason to relax anything.
        floor = _predating_floor()
        watch = (set(floor["loss_nodes"]) | set(floor["absent_files"])
                 if floor.get("usable") else set())
        ev = PR.predating_evidence(self.worktree, self.base,
                                  self.report.changed_paths, reports,
                                  root=self.worktree, watch=watch or None)
        def num(key: str):
            """The figure as measured, or None when it was not measured at all.

            `int(ev.get(key) or 0)` turns an unreadable report into a zero, and a zero
            `predating_total` is a MEASUREMENT — "this suite contains no predating
            nodes" — which is the one reading worse than no number, because the ledger
            row then answers the owed audit's question with a figure that was never
            taken. The module already blanks these to None on every `unevaluated` arm;
            the rung has to carry the blank rather than fill it.
            """
            val = ev.get(key)
            return None if val is None else int(val)

        total = num("predating_total")
        passed = num("predating_passed")
        counts.update({
            "predating_total": total,
            "predating_passed": passed,
            "predating_losses": num("loss_total"),
            "predating_failed": num("predating_failed"),
            "predating_absent_count": num("absent_total"),
            "predating_absent_files": list(ev.get("absent_files") or []),
            "predating_files": (None if ev.get("predating_files") is None
                                else int(ev["predating_files"])),
            "predating_status": ev.get("status"),
            "round_authored_share": ev.get("round_authored_share"),
            # The quarantined share (#4678 clause 1): how many predating nodes this
            # round's own diff excused from the lineage rule, and what fraction of the
            # predating population that is. `round_authored_share` counts every node in
            # a touched file, new ones included; this counts only nodes the file carried
            # at `base`, so it is the figure a v2 trigger can be set against without the
            # round diluting it by writing more tests. `num()` keeps the blank blank: a
            # run that read no report publishes None, and an absent row is what the
            # owed audit counts as 'did not run' rather than as zero.
            "quarantined_nodes": num("quarantined_nodes"),
            "quarantined_share": ev.get("quarantined_share"),
            # The ids behind that count (#4711), and the subset of them this run could not
            # run either. These are what make the row seedable as a floor and readable as a
            # baseline: a successor subtracts `predating_quarantined_unexercised_nodes`
            # along with `predating_unexercised_nodes`, and a node in neither is a hole it
            # really made. `quarantined_absent_files` is the same at file level — a file
            # this round edited that produced no node at all moves no other list.
            "quarantined_node_ids": list(ev.get("quarantined_node_ids") or []),
            "predating_quarantined_unexercised_nodes": list(
                ev.get("quarantined_unexercised_nodes") or []),
            "predating_quarantined_unexercised": num("quarantined_unexercised_total"),
            "predating_quarantined_absent_files": list(
                ev.get("quarantined_absent_files") or []),
            "predating_quarantined_absent": num("quarantined_absent_total"),
            "assertion_decreases": list(ev.get("assertion_decreases") or []),
            "assertion_decrease_total": int(ev.get("assertion_decrease_total")
                                            or len(ev.get("assertion_decreases") or [])),
            "predating_loss_nodes": list(ev.get("loss_nodes") or [])[:PREDATING_LOSS_NODE_CAP],
            "predating_loss_files": list(ev.get("loss_files") or []),
        })
        if ev.get("loss_nodes_truncated"):
            counts["predating_loss_nodes_truncated"] = True
        if ev.get("reasons"):
            counts["predating_reasons"] = [str(r)[:200] for r in ev["reasons"][:3]]

        decs = counts["assertion_decreases"]
        dec_note = ("; this round NET-WEAKENED assertions in "
                    + ", ".join(f"`{d['file']}` ({d['delta']})" for d in decs[:5])
                    + (f" (+{len(decs) - 5} more)" if len(decs) > 5 else "")
                    + " — reported, not refused: whether a decrease should refuse is "
                      "a ruling this round does not make") if decs else ""

        if ev.get("status") == PR.UNEVALUATED:
            # Never clean. The word and its reason have to be in the sentence a
            # reviewer reads, because everything downstream of this rung trusts a
            # green `tests` and cannot otherwise tell a graded suite from an
            # unexamined one (#679 clause 4, #721's basis-not-printed rule).
            return "", (PR.summary_line(ev) + "; the lineage dimension did not grade "
                        "this run and no claim of a clean predating suite is being "
                        "made" + dec_note)

        # What this run's loss set is subtracted from. The FLOOR when there is one,
        # because the floor is monotone and a newest-green-run reading is not: subtract
        # the newest green run and the round that opened a hole writes the record that
        # forgives every later round for the same hole, and is never refused for opening
        # it. The old reading stays as the fallback -- it is what graded every run of
        # #4548's own gate, and a first round after this landed has no floor to be
        # graded against, so the fallback is what keeps the instrument from refusing a
        # round for a hole it inherited the moment it switched on. Which of the two ran
        # is named in the note and carried on the event as `predating_floor_round`:
        # absent there means this run was graded by the moving baseline, and an audit
        # that wants only floor-graded rows has a key to ask for.
        # Read unconditionally and not only when there is no floor (#4711): the newest
        # green full run is the round whose quarantine could have hidden a hole from the
        # floor as well — a green landing retires only what it can SEE, so a hole it hid
        # never entered the floor's set and the next round would pay for it there too. When
        # the floor is unusable this same row is the differential's counterpart, so reading
        # it once here costs the walk that arm was already doing.
        baseline = _predating_baseline(exclude_round=self.round_id)
        if floor.get("usable"):
            base = {"unexercised": set(floor["loss_nodes"]),
                    "absent_files": set(floor["absent_files"]),
                    "round": floor["round_id"], "truncated": False}
            counts["predating_floor_round"] = floor["round_id"]
        else:
            base = baseline
        unexercised = [str(n) for n in (ev.get("unexercised_nodes") or [])]
        absent = [str(f) for f in (ev.get("absent_files") or [])]
        failed = int(ev.get("predating_failed") or 0)
        # The count is exact and the list is capped, in that order and named apart,
        # because the cap is what decides whether the NEXT round may subtract this
        # one's set: an unlabelled partial set reads as "those nodes were already not
        # running" for the ids that did not fit, which is the direction that lets a
        # round skip its way to green one batch of files at a time.
        counts["predating_unexercised"] = int(ev.get("unexercised_total")
                                              or len(unexercised))
        counts["predating_unexercised_nodes"] = unexercised[:PREDATING_FLOOR_NODE_PUBLISH]
        if (ev.get("unexercised_truncated")
                or len(unexercised) > PREDATING_FLOOR_NODE_PUBLISH):
            counts["predating_unexercised_truncated"] = True

        # The holes the baseline failed to REPORT, because its own diff quarantined them
        # (#4711). Applied whichever store graded this run: a floor round's seed set
        # already folds its own round's hidden holes in (`PR.loss_set_of` unions them), so
        # the union below is a no-op there and does the entire job when there is no floor —
        # which is every round until the first floor round exists, and is why #4711 had to
        # be filed at all. Without this term the subtraction is one-sided: `unexercised`
        # holds every predating node THIS round did not run, including one whose own file
        # states its skip is permanent, and the baseline that hid that node never listed
        # it — so the node reads as newly forbidden with no route to forgiveness, because a
        # refusal writes no green run and only a green run moves the baseline. That is the
        # trap SM_20261129_164309 closed on its successors with four `LLOYD_CI` skips.
        hidden_nodes = set(baseline.get("quarantine_unexercised") or ())
        hidden_files = set(baseline.get("quarantine_absent") or ())
        # The file-granular form a pre-#4711 baseline forces (see `_predating_baseline`):
        # it excuses anything in a file that round itself edited, coarser than the
        # node-level rule and exactly as coarse as that baseline's blind spot.
        hidden_paths = set(baseline.get("quarantine_files") or ())
        # The holes the baseline DID report, and which the floor never absorbed (#4728).
        # `base` is the floor whenever there is one, and the floor moves by retirements
        # alone (`predating.reconcile`: a node that ran green, or a file this round's diff
        # quarantined), which only ever REMOVES ids — so a hole a landed green round
        # published in its own list can never enter the floor, and no later round can
        # retire it either (retiring needs the node to have run green, and it did not). A
        # refusal writes no green run, so the round has no route to forgiveness either: that
        # is a hole nothing on the box can ever excuse, which is how SM_20261130_163350 was
        # refused at base e3698f1c on four `LLOYD_CI` skips 22 minutes after
        # SM_20261130_160959 landed past the same rail — that landing retired the coarse
        # `quarantine_files` arm which had covered them. Subtracting the baseline's own
        # published list is the weaker claim of the two excusals: #4711 forgives a hole that
        # round COULD NOT report, this one forgives a hole it STATED, in the very document
        # this differential is reading. Neither forgives a node that ran and passed there.
        # A missing list is not an empty one: `_predating_baseline` answers `None` for a
        # pre-#4548 row, and folding `None` would raise, so the fold is skipped and the
        # floor alone is what gets subtracted.
        published_nodes = (set(baseline["unexercised"])
                           if baseline.get("unexercised") is not None else set())
        published_files = (set(baseline["absent_files"])
                           if baseline.get("absent_files") is not None else set())

        def _inherited(node_id: str) -> bool:
            """Whether this node was already a hole as far as the baseline could tell."""
            return (node_id in hidden_nodes
                    or node_id.split("::")[0] in hidden_paths)
        # The differential needs EVERY side whole: a baseline whose id list was
        # capped, a baseline whose hidden-hole list was capped, a baseline whose own
        # published hole list was capped (#4728 — that list is subtracted now too, and a
        # capped one would silently forgive the ids that did not fit, which is the exact
        # direction that lets a round skip its way to green a batch of files at a time),
        # and a report whose own list was capped, cannot each be subtracted. With any of
        # them partial the rung falls to the count rail, which is the honest outcome: the
        # evidence cannot support a set difference.
        usable = (base.get("unexercised") is not None and not base.get("truncated")
                  and base.get("absent_files") is not None
                  and not baseline.get("truncated")
                  and not baseline.get("quarantine_truncated")
                  and not counts.get("predating_unexercised_truncated"))
        if usable:
            # A record this run legitimately leaves behind, published with its reason
            # (`predating.retirements`: a NODE only if it ran and passed, a FILE also if
            # this round's diff quarantined it). That list is the ONLY thing that ever
            # advances the floor, and only once this round's landing settles, so a round
            # cannot loosen the floor by being green -- it has to land, and say what it
            # retired. The node leg has had no quarantine arm since #4742: the arm is what
            # deleted four permanently-skipped nodes from the floor, and the floor is the
            # only place a quarantined skip is ever written down again.
            counts["predating_retired_nodes"] = [
                {k: str(v)[:120] for k, v in rec.items()}
                for rec in PR.retirements(ev, floor)[:PR.MAX_RETIREMENTS]]
            # `excused` is the floor's hole set plus the three things the baseline knew
            # about that the floor may lack: what its quarantine hid from its own lists
            # (#4711) and what it published but never got into the floor (#4728);
            # `new_loss` is the residue, so a node that RAN GREEN in the baseline and is
            # skipped now is in none of those sets and is still named below.
            excused = set(base["unexercised"]) | hidden_nodes | published_nodes
            excused_absent = (set(base["absent_files"]) | hidden_files
                              | published_files)
            new_loss = [n for n in unexercised
                        if n not in excused and not _inherited(n)]
            new_absent = [f for f in absent
                          if f not in excused_absent and f not in hidden_paths]
            # The third term, and the one that was missing (#4783). Both terms above read
            # PRIOR ROUNDS' published lists, and a node a landing ADDS, already marked,
            # reaches none of them: `predating.py` counts a node as quarantined only if the
            # name existed at that round's base, so the round that planted a marked skip
            # recorded it in no hole list, and every round based at or after it is refused
            # for a mark it cannot have written. That is SM_20261202_112042's refusal —
            # `newly forbidden node(s) (1):
            # tests/test_observation_compression_eval.py::test_the_corpus_the_published_note_names_still_has_that_size`
            # — a node `@needs_frontier_artifacts` marked in the round's own base blob.
            # So the differential asks the base commit directly. Applied only to files
            # OUTSIDE this round's diff (predating by construction, and asserted here
            # rather than trusted), which is what keeps the term from ever excusing a mark
            # the round itself wrote: in a file it edited, the marker would be IN the diff.
            touched = self._touched_paths()
            base_skipped = PR.skip_marks_at_base(
                self.worktree, self.base,
                [n for n in new_loss if n.split("::")[0] not in touched])
            base_inherited = [n for n in new_loss if base_skipped.get(n)]
            if base_inherited:
                keep = set(base_inherited)
                new_loss = [n for n in new_loss if n not in keep]
            # A hole the grading store already holds is inherited in the plainest sense
            # there is (#4742). The floor IS the record of "this node was already not
            # running", so a node it names is not this round's loss — but it must still be
            # COUNTED and NAMED, because `predating_new_unexercised_total: 0` with nothing
            # beside it is a figure no reader can audit, and the residue being 0 is exactly
            # the claim a reviewer needs to be able to check. The floor round's id travels
            # with it for the same reason: the round acting on this line is not the round
            # that can still open the floor file.
            recorded = ([n for n in unexercised if n in base["unexercised"]]
                        if counts.get("predating_floor_round") else [])
            inherited = [n for n in unexercised if n not in base["unexercised"]
                         and _inherited(n)]
            inherited_absent = [f for f in absent if f not in base["absent_files"]
                                and f not in hidden_files and f in hidden_paths]
            # A hole excused ONLY by the baseline's published list is invisible to
            # `_inherited`, which knows the quarantine arms and nothing else, so without a
            # population of its own it falls out of `new_loss` AND out of `inherited` — the
            # count stays 0 and the hole goes dark, which is the blindness #4711 clause 3
            # exists to prevent. It is booked and named beside the other three populations,
            # and kept as a separate list because the four have different excuses: what the
            # floor holds, what the baseline could not see, what the base commit already
            # marked, and what the baseline stated out loud.
            published_loss = [n for n in unexercised
                              if n not in base["unexercised"] and not _inherited(n)
                              and n in published_nodes]
            published_absent = [f for f in absent
                                if f not in base["absent_files"]
                                and f not in hidden_files and f not in hidden_paths
                                and f in published_files]
            counts["predating_inherited_skips"] = (len(inherited) + len(inherited_absent)
                                                   + len(recorded) + len(base_inherited)
                                                   + len(published_loss)
                                                   + len(published_absent))
            counts["predating_inherited_skip_nodes"] = (
                recorded + inherited + base_inherited + published_loss)[:50]
            # Published apart as well as folded in, so a reader can tell WHICH of the four
            # terms excused a node: the floor's record, the baseline's hidden hole, this
            # base-blob marker and the baseline's own published list are four different
            # whys, and a figure that averages them cannot be audited back to a commit.
            counts["predating_base_inherited_skips"] = len(base_inherited)
            counts["predating_base_inherited_skip_nodes"] = base_inherited[:50]
            counts["predating_published_skips"] = (len(published_loss)
                                                   + len(published_absent))
            counts["predating_published_skip_nodes"] = (published_loss
                                                        + published_absent)[:50]
            counts["predating_new_unexercised"] = new_loss[:PREDATING_LOSS_NODE_CAP]
            counts["predating_new_unexercised_total"] = len(new_loss)
            counts["predating_new_absent_files"] = new_absent[:50]
            rail = ("differential against "
                    + (f"the loss floor recorded by {base['round']}"
                       if counts.get("predating_floor_round")
                       else f"the full run of {base['round']}")
                    + f", which left {len(base['unexercised'])} predating node(s) "
                      "unexercised")
            # The excused holes stay VISIBLE (#4711 clause 3): the whole reason this term
            # exists is a hole nobody could see, so a silent subtraction would just move
            # the blindness somewhere quieter. The number, the round it came from, and the
            # reason it had to be excused all go in the note the reviewer reads.
            # The floor-recorded holes get their own sentence, with their own why, and
            # are NOT folded into the clause below: that one excuses a hole the baseline
            # could not see, and this one excuses a hole the store says out loud. A
            # reader who is told the wrong why goes looking in the wrong round (#4742).
            recorded_note = (
                "; excused " + f"{len(recorded)} predating node(s)"
                + (f" ({', '.join(sorted(recorded)[:5])})" if recorded else "")
                + f" the loss floor of {base['round']} already records as unexercised") if (
                recorded and not counts.get("predating_unexercised_truncated")) else ""
            # The base-marker holes get a THIRD sentence and a third why, for the reason
            # #4742 states: a reader told the wrong why goes looking in the wrong round.
            # The floor says "the store already holds this"; the baseline clause below says
            # "the baseline round could not see this"; this one says "the commit this round
            # was graded on top of already carried the mark", and names that commit, because
            # it is the one blob every later round reads and the only thing a reader can go
            # and look at (`git show <base>:<file>`) to check the claim themselves.
            base_note = (
                "; excused "
                + f"{len(base_inherited)} predating node(s)"
                + " whose skip marker this round's own base commit "
                + f"{self.base[:10]} already carries on that function, in a file this "
                  "round's diff does not touch — the mark is not this round's, and no "
                  "round based at or after that commit can have written it: "
                + ", ".join(sorted(base_inherited)[:_DETAIL_LIST_MAX_IN_PROSE])
                + (f", +{len(base_inherited) - _DETAIL_LIST_MAX_IN_PROSE} more (all in "
                   "data.predating_base_inherited_skip_nodes)"
                   if len(base_inherited) > _DETAIL_LIST_MAX_IN_PROSE else "")
            ) if base_inherited else ""
            excused_parts = []
            if inherited:
                excused_parts.append(
                    f"{len(inherited)} predating node(s)"
                    + (f" ({', '.join(sorted(inherited)[:5])})" if inherited else ""))
            if inherited_absent:
                excused_parts.append(
                    f"{len(inherited_absent)} predating test file(s)"
                    + (f" ({', '.join(sorted(inherited_absent)[:5])})"
                       if inherited_absent else ""))
            excused_note = (
                "; excused " + " and ".join(excused_parts) + " that the baseline round "
                f"{baseline['round']} also left unexercised without recording — its own "
                "diff quarantined their files, which hides a skip from every hole list it "
                "publishes" + (" (excused at file granularity: that baseline recorded its "
                               "quarantine as a count only)"
                               if not baseline.get("quarantine_precise") else "")) if (
                excused_parts and not baseline.get("quarantine_truncated")) else ""
            if baseline.get("quarantine_truncated"):
                excused_note = ("; the baseline round's own hidden-hole list was "
                                "truncated, so that term was not applied and only its "
                                "recorded hole set was subtracted")
            # The fourth excuse says its own reason, because the one above is false for it:
            # a folded hole is one the baseline PUBLISHED, having quarantined nothing, so a
            # note that attributed it to that round's quarantine would send the reader to a
            # diff that does not hold it. This segment can only fire when a floor graded the
            # run (with the baseline as `base`, its own list is subtracted twice over and
            # `published_loss` is empty by construction), so naming the floor is always true.
            published_parts = []
            if published_loss:
                published_parts.append(f"{len(published_loss)} predating node(s)"
                                       f" ({', '.join(sorted(published_loss)[:5])})")
            if published_absent:
                published_parts.append(
                    f"{len(published_absent)} predating test file(s)"
                    f" ({', '.join(sorted(published_absent)[:5])})")
            published_note = (
                "; excused " + " and ".join(published_parts) + " that the baseline round "
                f"{baseline['round']} published in its own hole list, which the loss floor "
                f"{base['round']} never absorbed — the floor advances only on retirements "
                "of a settled round, or on a re-seed, so a hole a landed green round "
                "records is unforgivable by every later round until one of those happens "
                "unless it is folded here"
                if published_parts else "")
            excused_note = recorded_note + base_note + excused_note + published_note
            if new_loss or new_absent:
                files = sorted({n.split("::")[0] for n in new_loss} | set(new_absent))
                # The two populations are named apart and each with its own count,
                # because the reader's next action differs: a node that did not run is
                # a mark to hunt, a file that produced nothing is an import or a
                # module-level skip. "3 node(s)/file(s)" names neither.
                parts = []
                if new_loss:
                    parts.append(f"{len(new_loss)} predating test node(s) did not run")
                if new_absent:
                    parts.append(f"{len(new_absent)} predating test file(s) produced no "
                                 "node at all")
                # The node ids ride in the blame beside the file list. A file names
                # where to look; the id names WHICH node may not go, and against a floor
                # this run's set may hold ten of them, so the count is stated apart from
                # the ids shown rather than implied by how many fit in the line.
                _shown = ", ".join(sorted(new_loss)[:_DETAIL_LIST_MAX_IN_PROSE])
                if len(new_loss) > _DETAIL_LIST_MAX_IN_PROSE:
                    _shown += f", +{len(new_loss) - _DETAIL_LIST_MAX_IN_PROSE} more"
                blame = (" and ".join(parts) + " in test files this round did NOT "
                         "change, so this pass would rest on a hole in a suite this "
                         f"round did not write (rail: the differential against "
                         f"{base['round']}, which left {len(base['unexercised'])} "
                         f"predating node(s) unexercised): {_name_ids(files)}"
                         + (f" — newly forbidden node(s) ({len(new_loss)}): {_shown}"
                            if new_loss else ""))
                return blame, (f"{len(new_loss)} node(s) newly unexercised, "
                               f"{len(new_absent)} predating test file(s) newly silent; "
                               f"rail: {rail}" + excused_note + dec_note)
            # "already so in the floor round" is the sentence for a hole the floor carries.
            # A folded hole is already so in the BASELINE row and not in the floor, so the
            # sentence names whichever of the two actually holds it.
            already = (f"already so in {base['round']}"
                       if not published_parts else
                       f"already recorded as such by {base['round']} or by the newest green "
                       f"full run {baseline['round']}")
            note = (f"{PR.summary_line(ev)}; {len(unexercised)} predating node(s) "
                    f"unexercised and {len(absent)} predating file(s) silent, every one "
                    f"of them {already}; rail: {rail}"
                    + excused_note + dec_note)
            return "", note

        ceiling = _skip_ceiling(exclude_round=self.round_id)[0]
        # Name WHICH side was missing or partial: the count rail fires for four different
        # holes in the evidence and "no predating baseline on record" is true of exactly one
        # of them. A reader told their own list was capped knows to widen the cap; one told
        # there is no baseline goes looking for a run that is sitting on disk.
        partial = []
        if base.get("unexercised") is None or base.get("absent_files") is None:
            partial.append("no predating baseline on record")
        elif base.get("truncated"):
            partial.append(f"the hole set recorded by {base['round']} was capped")
        if counts.get("predating_floor_round") and baseline.get("truncated"):
            partial.append(f"the hole list published by the newest green full run "
                           f"{baseline['round']} was capped")
        if baseline.get("quarantine_truncated"):
            partial.append("the hidden-hole list of the newest green full run was capped")
        if counts.get("predating_unexercised_truncated"):
            partial.append("this round's own hole list was capped")
        rail = (", ".join(partial or ["the differential was unusable"])
                + ", so the count rail was applied "
                "instead of the differential: "
                f"{ceiling}, the rung's own derived skip "
                "ceiling")
        if counts["predating_losses"] > ceiling:
            files = list(ev.get("loss_files") or []) + absent
            return (f"{counts['predating_losses']} predating node(s) did not run to "
                    f"completion with no earlier full run to compare against, and that "
                    f"is past the rail the rung already allows for skips ({ceiling}): "
                    f"{_name_ids(sorted(set(files)))}"), (
                f"{PR.summary_line(ev)}; rail: {rail}" + dec_note)
        note = (f"{PR.summary_line(ev)}; {len(unexercised)} predating node(s) "
                f"unexercised, {failed} failed"
                + (f", {len(absent)} predating test file(s) produced no node"
                   if absent else "")
                + f"; rail: {rail}" + dec_note)
        return "", note

    def _predating_carried(self, counts: dict, only: list[str] | None) -> tuple[str, str]:
        """The partial-run arm: name where the carried figures came from (#4548)."""
        entry = (self._reuse_load() or {}).get("tests") or {}
        data = entry.get("data") if isinstance(entry, dict) else None
        carried = isinstance(data, dict) and data.get("predating_status") in \
            (PR.CLEAN, PR.LOSSES) and str(entry.get("base") or "") == self.base
        if not carried:
            counts["predating_status"] = PR.UNEVALUATED
            # None, not 0. `predating_total: 0` on the ledger says "this suite holds no
            # predating nodes", which is a measurement, and this arm took none — the run
            # covered a handful of changed files and had no full run to carry. The module
            # blanks the same four figures on its own `unevaluated` arms (`_unmeasured`)
            # and `to_event.measured` was written to preserve that blank; a zero written
            # here would reach `promotions.jsonl` as a figure and the owed audit's rate
            # would count a hole as a denominator.
            counts["predating_total"] = None
            counts["predating_passed"] = None
            counts["round_authored_share"] = None
            # Same blank, same reason: a delta-only run quarantined nothing because it
            # graded nothing, and a `0` here would read to the v2 trigger as "this round
            # excused none of its predating nodes" — the false zero this arm exists to
            # avoid writing.
            counts["quarantined_nodes"] = None
            counts["quarantined_share"] = None
            counts["assertion_decreases"] = []
            counts["predating_reasons"] = [
                f"this run covered only the {len(only or [])} changed test file(s), and "
                "no full run of the predating suite is on record for this base to carry"]
            return "", ("predating lineage UNEVALUATED: a delta-only run cannot grade "
                        "the predating suite and no full run is on record to carry; "
                        "no claim of a clean predating suite is being made")
        for key in ("predating_total", "predating_passed", "predating_losses",
                    "predating_unexercised", "predating_files", "round_authored_share",
                    "quarantined_nodes", "quarantined_share", "assertion_decreases"):
            counts[key] = data.get(key)
        counts["predating_status"] = data.get("predating_status")
        counts["predating_carried_from_head"] = str(entry.get("head") or "")
        counts["predating_partial_run"] = True
        return "", ("predating lineage NOT re-exercised: the figures below were "
                    f"produced by the full run at head {str(entry.get('head') or '?')[:8]}"
                    f" ({data.get('predating_passed')}/{data.get('predating_total')} "
                    f"predating nodes passed, status {data.get('predating_status')}), "
                    f"and this run covered only {len(only or [])} changed test file(s)")

    def _tests_pass(self, counts: dict, only: list[str] | None, extra: dict):
        """The pass tail of the `tests` rung, shared by a green run and a run
        whose every failure is pre-existing or flaky — so a pass on a red tree
        is held to exactly the floors a green one is.

        `extra` rides onto the data (and the detail's lead, via
        `extra["_lead"]`, which is popped): the pre-existing and flaky ids.
        """
        extra = dict(extra or {})
        lead = str(extra.pop("_lead", "") or "")
        # The lineage dimension (#4548), read from the junit report(s) this run already
        # wrote: which of the nodes that passed existed before this round did. Computed
        # once, up here, because both arms below carry it — the partial one as a figure
        # whose freshness is named, the full one as a rule — and a check that could not
        # run has to say so on whichever verdict this turn reaches.
        pred_blame, pred_note = self._predating_ruling(counts, only)
        # #1691: a run that skipped its pinned assertions is a pass with a hole in
        # it, and the hole has to be in the sentence a reviewer reads. `6 skipped`
        # out of a 12,700-test suite is invisible in a count; the finding that names
        # the file, the number of pins and the reason is not.
        findings = counts.get("pin_findings") or []
        pins = ("; " + "; ".join(findings)) if findings else ""
        if only:
            # A partial run answers a narrower question, so the whole-suite
            # floors below do not apply — they would fail every partial run
            # by construction. The removed-files check still runs.
            removed = [p for p in self.report.changed_paths
                       if TP.is_test_path(p, self.worktree) and not (self.worktree / p).exists()]
            if removed:
                return False, (f"test files removed by this round: {removed}"), {**counts, **extra}
            # Nothing is REFUSED on the lineage axis in this arm: the predating suite
            # was not re-exercised, so the only honest move left is `pred_note`, which
            # names the run the figures were carried from — or says they could not be
            # carried at all.
            return True, (lead + f"pytest (partial, {len(only)} changed test file(s) since the "
                          f"last full run): {counts['passed']} passed, "
                          f"{counts['tests_skipped']} skipped" + pins
                          + ("; " + pred_note if pred_note else "")), {
                              **counts, **extra, "partial": True, "only": list(only)}

        # Non-negotiable under auto-landing: `pytest -q` exits 0 if the round
        # simply deleted the test that was failing.
        # Non-negotiable under auto-landing: `pytest -q` exits 0 if the round
        # simply deleted the test that was failing. The figure compared is no longer
        # the bare literal (#3250) but `max(literal, PYTEST_FLOOR_FRACTION x median of
        # the five newest green FULL rungs)`, read from the ledger per call: 1000 was
        # budgeted against a ~9,600-test suite where it was a tenth of it, and the
        # green full rungs of 2026-10-24 report `collected` 21,298-21,348, so held
        # absolute it had fallen under 5% of the thing it bounds. `collected` here is
        # the run's own run-plus-skipped total, not pytest's collection report
        # (`_PYTEST_COUNT_WORDS`), so it cannot tell a full run from a twentieth of
        # one, and a worker that dies without printing a FAILED line is exactly that
        # shape (#2999, #3205) — with `_refused_whole_suite_rerun` refusing the re-run
        # that used to catch it. Each literal is kept for two jobs: it is the FLOOR the
        # derived figure may never go under, and it is the whole figure when no ledger
        # is readable, which is every unit test here and the vacuity probe's floor-at-0
        # mutant. The detail keeps naming the literal as `floor N` and adds the base and
        # the fraction beside it, the way `_skip_ceiling_note` spells the skip rail: a
        # rail nobody can read off `gate.json` is a rail nobody can debug a week later.
        min_collected, min_passed, base_collected, base_passed = _pytest_floors(
            self.round_id)
        if counts["collected"] < min_collected:
            return False, (f"only {counts['collected']} tests collected "
                           f"(floor {min_collected}) — did the round delete tests? "
                           + _pytest_floor_note(min_collected, PYTEST_MIN_COLLECTED,
                                                base_collected, "collected")), {
                               **counts, "collected_floor": min_collected,
                               "collected_floor_base": base_collected, **extra}
        # ...and it exits 0 just as happily having collected everything and RUN
        # nothing. A collected-count floor alone is satisfied by a suite that
        # skipped itself wholesale, which is a one-line conftest change away.
        if counts["passed"] < min_passed:
            return False, (f"only {counts['passed']} tests passed "
                           f"(floor {min_passed}) of {counts['collected']} "
                           f"collected, {counts['tests_skipped']} skipped — the suite "
                           "was collected but not run "
                           + _pytest_floor_note(min_passed, PYTEST_MIN_PASSED,
                                                base_passed, "passed")), {
                               **counts, "passed_floor": min_passed,
                               "passed_floor_base": base_passed, **extra}
        # The rail is derived for this run (#3143): the base tree's own skip count
        # plus a fixed headroom, floored at the absolute `PYTEST_MAX_SKIPPED`. Read
        # here, after the collected and passed floors have had their say, so a run
        # that never started pytest does not pay for a ledger probe. Both numbers
        # ride into `data`, and the pair names itself in the detail below, because
        # the store the base is read from moves — a `gate.json` has to keep saying
        # what rail it was judged against a week after the sweep ate those rounds.
        ceiling, base = _skip_ceiling(self.round_id)
        counts["skip_ceiling"], counts["skip_base"] = ceiling, base
        counts["skip_headroom"], counts["skip_floor"] = (
            PYTEST_SKIP_HEADROOM, PYTEST_MAX_SKIPPED)
        ceiling_note = _skip_ceiling_note(ceiling, base)
        if counts["tests_skipped"] > ceiling:
            return False, (f"{counts['tests_skipped']} tests skipped "
                           f"(limit {ceiling}) — a round that skips its way "
                           "to green is not a round that passed"), {**counts, **extra}
        removed = [p for p in self.report.changed_paths
                   if TP.is_test_path(p, self.worktree) and not (self.worktree / p).exists()]
        if removed:
            return False, f"test files removed: {removed}", {**counts, **extra}
        # The lineage rule (#4548), after the removed-file check on purpose: a deleted
        # test file is the more specific finding, and naming it first is what keeps a
        # reviewer from reading a hole-in-the-suite message about a file they can see
        # was deleted. Everything the rule judged is already in `counts`, so the
        # refusal's data carries the figures too.
        if pred_blame:
            return False, pred_blame, {**counts, **extra}
        flinched, history, history_runs = _flinch_record(counts, self.round_id)
        # Finding 3: a flinch nobody owns can be a cross-file leak the candidate
        # introduced, which a per-file serial re-ask cannot reproduce by construction.
        owned, own_mode = _owned_flinches(self, flinched, history, history_runs)
        if owned:
            counts["parallel_only_owned"] = owned
            if own_mode == "enforce":
                return False, self._tests_verdict(
                    f"{len(owned)} node(s) in files this round touched failed under "
                    f"parallel load, passed serially, and flinched in none of the last "
                    f"{history_runs} full runs — a cross-file leak or a load-sensitive "
                    f"test this round introduced: {_name_ids(owned)}",
                    counts, ""), {**counts, **extra, "new_failures": owned}
        counts["parallel_only_filed"] = self._file_parallel_only(flinched, history)
        # On the pass too, not only on the failure branches: the one reading that
        # says whether the suite ran redirected is worth nothing if it is absent
        # from every report where nothing went wrong.
        counts["home"] = self.home_isolation
        # #3431: the same treatment for the two pytest floors. Both figures were
        # read above to judge this run, and until now they were written into `data`
        # only on the two refusal branches — so no green rung in the store has ever
        # carried a pytest rail, and an owed check that wants to know what a green
        # round was cleared against has to re-derive the median itself. It cannot:
        # the base is a MOVING median of the five newest green full rows, so the
        # pair a rung was judged against stops existing once five newer green rungs
        # land, and the note and the four keys are the only record of it that
        # survives. That is the property `_skip_ceiling_note`'s own docstring states
        # for the skip rail, in the same words, on the same rung. The keys are the
        # refusal branches' names, so one reader can ask either kind of row the same
        # question.
        counts["collected_floor"] = min_collected
        counts["passed_floor"] = min_passed
        counts["collected_floor_base"] = base_collected
        counts["passed_floor_base"] = base_passed
        collected_floor_note = _pytest_floor_note(min_collected, PYTEST_MIN_COLLECTED,
                                                  base_collected, "collected")
        passed_floor_note = _pytest_floor_note(min_passed, PYTEST_MIN_PASSED,
                                               base_passed, "passed")
        return True, (lead + f"{counts['passed']} passed, {counts['xfailed']} xfailed, "
                      f"{counts['tests_skipped']} skipped"
                      + (f" ({counts['workers']} workers)" if counts.get("workers", 1) > 1 else "")
                      # #3143: the margin, on the line, on every green round — the
                      # whole point of deriving the rail is that a reader can see
                      # how much of it a round used without re-probing a ledger
                      # that has since been swept. Placed before the flinch clause
                      # and the pin findings, which are the parts a long detail has
                      # to be able to lose to the 2000-char cap (#2726).
                      + f"; {ceiling_note}"
                      # #3431: both pytest rails beside the skip rail, for the same
                      # reason and in the same slot — ahead of the flinch clause and
                      # the pins is what keeps them whole under `DETAIL_MAX_CHARS`.
                      + f"; {collected_floor_note}; {passed_floor_note}"
                      # #4548: the lineage clause sits ahead of the flinch clause and
                      # the pins for the same reason the rails do — a long detail loses
                      # its tail to `DETAIL_MAX_CHARS`, and this is the sentence that
                      # says whether the pass was graded on evidence the round could
                      # not have edited.
                      + (f"; {pred_note}" if pred_note else "")
                      + (f"; {len(flinched)} failed only under parallel load and passed "
                         f"serially: {_name_flinched(flinched, history, history_runs)}" if flinched else "")
                      + (f"; {len(owned)} of those are this round's own (in a file it "
                         f"touched, no flinch in the last {history_runs} runs)" if owned else "")
                      # #1691: the counts say how many tests ran; they cannot say that
                      # a file's own pinned assertions ran NONE of them. Six skips inside
                      # a 40-skip budget is invisible in a total, so the finding the file
                      # prints is repeated here, in the line a reviewer reads.
                      + pins), {**counts, **extra}

    def _touched_paths(self) -> set[str]:
        """The round's own diff. `preflight` records it; a direct call of the
        rung (no preflight) reads it from git. Empty when neither can say."""
        if self.report.changed_paths:
            return set(self.report.changed_paths)
        try:
            return set(W.changed_paths(self.worktree, self.base))
        except Exception:  # noqa: BLE001
            return set()

    def _base_failures(self, untouched_ids: list[str],
                       touched_ids: list[str] | None = None
                       ) -> tuple[set[str], str, bool, bool, list[dict]]:
        """`(base_failed, note, conclusive, cached, unattributed)` for both groups.

        Two groups, asked in separate pytest runs, deliberately not one.
        `untouched_ids` are failing nodes in files this diff does NOT touch;
        `touched_ids` are the failing nodes in files it DOES touch, and have been
        asked node-by-node since #4649 — the round rewrote that file, so "is anything
        in here red at base" is not the question about them; "was THIS node already
        red" is, which is the question the untouched nodes are asked. Both groups are
        asked by NODE id now. A file-level batch re-runs every node of every named
        file, which is what made this probe the slowest thing in the rung: three
        base-red coverage nodes took 3.02 s by node against 256 s idle / 469 s loaded
        by file (item #5254), against a `EXTERNAL_PROBE_TIMEOUT` that stays a fixed
        600 s however many files the tree has grown since it was set. The by-file
        probe survives as the fallback for the one thing a by-node run cannot answer:
        a node id pytest cannot resolve at base has no base state to ask about, and
        its FILE is the only thing a probe can still speak for.

        One aborted by-node batch does not decide its group either way. An
        unresolvable id makes pytest exit 4 with `ERROR: not found:` and run NOTHING —
        measured on 2026-11-27 in a base checkout, one round-added node beside a real
        one printed `no tests ran in 0.48s` — so the recovery below re-asks, by node,
        the ids outside that node's own file, and re-asks only that file by file. An
        id no probe answered is returned in `unattributed` (one entry per leg, with
        the ids and the leg's note) rather than being charged to the round or excused.

        The per-base red set answers first (`state.read_red_set`, fresh within
        `automod.gate.red_set_max_age_s`) — per group, on the same rule as ever:
        when every id of that group is already known to fail at this exact base,
        that group's throwaway-worktree probe is skipped. It applies only to
        nodes that failed at HEAD, so a stale entry can skip a probe, never hide
        a failure. A conclusive probe is merged back in; an INCONCLUSIVE one
        writes nothing. `cached` says no probe ran at all.

        `conclusive` is judged per id, not per batch: it is False exactly when some
        id this was asked about has no answer, which is the condition the `tests`
        rung fails closed on. A leg whose batch aborted but whose every id was
        answered by the recovery has an answer, and says so.
        """
        touched_ids = list(touched_ids or ())
        if not untouched_ids and not touched_ids:
            return set(), "no failing nodes to probe at base", True, False, []
        try:
            entry = S.read_red_set(self.base, float(_gate_cfg("red_set_max_age_s", RED_SET_MAX_AGE_S)))
        except Exception:  # noqa: BLE001 — a cache is not the gate
            entry = None
        base_failed: set[str] = set()
        notes: list[str] = []
        unattributed: list[dict] = []
        conclusive = True
        probed_any = False

        def _probe(ids: list[str], store: Path | None, missing_file: str,
                   by_node: bool = True) -> tuple[set[str], str]:
            # Beside `gate.json`, for the reason in `_failures_at_base`. One sidecar
            # per LEG, not per mode: the writer rewrites the whole file, so the two
            # legs' bodies must not share one (#4649's reason for the second file),
            # and a leg that asks by node id and then re-asks one file whole still
            # answers one question — the aborted batch stores nothing, so the
            # recovery's bodies are the only ones in that leg's file. The pickup
            # probe in `red_tree_state_at_head` passes nothing and keeps the
            # behaviour it has always had.
            return _failures_at_base(
                self.python, self.live, self.base, ids,
                W.round_dir(self.round_id), self._child_env(isolate_home=True),
                by_node=by_node, missing_file=missing_file, excerpt_path=store)

        for ids, store, missing in (
                (list(untouched_ids), base_probe_excerpts_path(self.round_id), "unresolved"),
                (touched_ids, base_probe_node_excerpts_path(self.round_id), "omit")):
            if not ids:
                continue
            if entry and set(ids) <= set(entry["nodes"]):
                base_failed |= set(ids)
                notes.append(
                    f"red set cached for base {self.base[:8]} (recorded by "
                    f"{entry.get('by') or '?'}, {int(time.time() - entry['ts'])}s ago): "
                    f"all {len(ids)} already failing; probe skipped")
                continue
            probed_any = True
            failed, note = _probe(ids, store, missing)
            notes.append(note)
            asked = set(ids)
            # Every node id this leg asked about that its by-node run named and
            # could not resolve at base. Such an id has no base state to ask about,
            # and `ERROR: not found:` exits 4 having run NOTHING — so the abort took
            # the answer for every other id in the batch with it too.
            unresolved = [t for t in _unresolved_from_note(note) if t in asked]
            whole = {t.split("::", 1)[0] for t in unresolved}
            answered: set[str] = set()  # ids some probe actually spoke for
            if whole:
                # Only the file(s) holding an id pytest could not name get the
                # by-file probe, and at whole-file granularity: such an id cannot be
                # asked by node — that is exactly why the batch died — and a whole
                # file is the expensive question (256 s idle / 469 s loaded measured
                # on one file, against 3.02 s for three nodes), so the fallback stays
                # bounded by the files that are genuinely unknown. A bare path is also
                # the only target that cannot itself be missing at base, so the
                # recovery cannot abort the way the batch did. Every degraded file is
                # named and counted in the note. The ids the aborted batch never ran
                # are NOT re-run here — they are reported below as unattributed, never
                # charged and never dropped (#5254 clause 1).
                degraded_files = sorted(whole)
                degraded_ids = {t for t in ids if t.split("::", 1)[0] in whole}
                d_failed, d_note = _probe(degraded_files, store, missing, by_node=False)
                failed = d_failed
                notes.append(
                    f"{len(degraded_files)} file(s) re-probed whole: "
                    f"{', '.join(degraded_files)} — "
                    f"{len(unresolved)} node id(s) unresolved at base")
                if _probe_conclusive(d_note):
                    answered |= degraded_ids
            elif _probe_conclusive(note):
                answered = asked
            base_failed |= failed
            # An id is unattributable when no probe that ran ever spoke for it: a leg
            # that reached no verdict (a timeout, a crash, a pytest with no summary),
            # or an id the aborted batch never got to and the recovery did not
            # re-ask. Those ids are reported and refuse the round — never excused by
            # a timeout, never charged as the round's own either — and every id a
            # probe DID answer keeps its attribution, which is why this is computed
            # per id and not per leg (#5254 clause 3).
            left = sorted(asked - answered - failed)
            if left:
                conclusive = False
                unattributed.append({"ids": left, "note": note})
        if conclusive and probed_any:
            try:
                S.write_red_set(self.base, sorted(base_failed), by=self.round_id, merge=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] could not record the red set: {exc}")
        return base_failed, " | ".join(notes), conclusive, not probed_any, unattributed

    def _files_red_tree(self) -> bool:
        """Whether this gate may write the red-tree item: the switch is on and
        the gate is judging against the production tree. A test that builds a
        Gate over a throwaway repo must never reach the real board."""
        if not _gate_cfg("file_red_tree", True):
            return False
        try:
            return Path(self.live).resolve() == LIVE_ROOT.resolve()
        except Exception:  # noqa: BLE001
            return False

    def _file_parallel_only(self, flinched: list[str], history: dict[str, int]) -> list[int]:
        """File or update one open item per recurring parallel-only node (#5428).

        Only the live production gate may write the real board; throwaway Gate
        tests redirect the backlog module itself, matching red-tree filing.

        Threshold two means the node appeared in at least two of the twenty full
        runs already counted by `_flinch_record`.  Filing failure is reported in
        the rung detail, never turned into a test verdict.
        """
        from scripts.automod import backlog as B

        if not self._files_red_tree():
            return []
        filed: list[int] = []
        for node in sorted({str(n) for n in flinched}):
            occurrences = int(history.get(node, 0))
            if occurrences < PARALLEL_ONLY_FILE_THRESHOLD:
                continue
            name = f"Recurring parallel-only failure: {node}"
            body = (f"Failed only under parallel load in {occurrences} of the last "
                    f"{len(history) and PARALLEL_ONLY_HISTORY_RUNS} full runs and passed "
                    "serially. Own and fix the load-sensitive test.")
            try:
                items = B.all_items(boards=("lloyd",))
                existing = next((item for item in items
                                 if item.status in B.OPEN_STATUSES
                                 and PARALLEL_ONLY_TAG in item.tags
                                 and (node == item.name.removeprefix(
                                     "Recurring parallel-only failure: ")
                                      or node in item.body)), None)
                if existing is None:
                    item = B.new_item(name, body, priority="low",
                                      tags=(PARALLEL_ONLY_TAG,), status="up_next",
                                      board="lloyd")
                else:
                    item = existing
                B.update_frontmatter(item.path, {
                    "parallel_only_node": node,
                    "parallel_only_occurrences": occurrences,
                    "parallel_only_last_round": self.round_id,
                }, activity=f"parallel-only recurring node updated by {self.round_id}")
                filed.append(item.id)
            except Exception as exc:  # filing never changes the tests verdict
                print(f"[gate] could not file parallel-only node {node}: {exc}")
        return filed

    def _file_red_tree(self, pre_existing: list[str]) -> int | None:
        if not pre_existing or not self._files_red_tree():
            return None
        try:
            from scripts.automod import backlog as B
            res = B.file_red_tree_item(self.base, pre_existing, self.round_id,
                                       sorted(self._touched_paths()), live_root=self.live)
            if res:
                return int(res["item_id"])
            # Nothing written (already covered): name the open item that covers
            # them, so the round is told who owns these failures.
            items = B.open_red_tree_items()
            wanted = set(pre_existing)
            for it in items:
                covered = {str(n) for n in (B._red_tree_fm(it).get("red_tree_nodes") or [])}
                if wanted & covered:
                    return it.id
            return items[0].id if items else None
        except Exception as exc:  # noqa: BLE001 — a filing failure is never the gate
            print(f"[warn] could not file the red-tree item: {exc}")
            return None

    def _close_healed_red_tree(self) -> list[int]:
        if not self._files_red_tree():
            return []
        try:
            from scripts.automod import backlog as B
            # `own_item`: the round's own red-tree item is closed by its landing,
            # never by its own green run (red_tree.close_healed_red_tree).
            return B.close_healed_red_tree(self.base, self.round_id, self.live,
                                           touched=sorted(self._touched_paths()),
                                           own_item=getattr(self, "item_id", None) or None)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] could not close a healed red-tree item: {exc}")
            return []

    def _tests_verdict(self, blame: str, counts: dict, trail: str) -> str:
        """A failing `tests` verdict, in the order a reader needs it (#2726).

        The blame FIRST, the statistics after it. The old order — `pytest failed
        ({counts})`, with the attribution appended behind it — meant the part that
        survived the runner's cap was the stats dict, and that dict carries every
        node list the run produced. In round SM_20261014_233144 the stored detail
        was 2000 characters of load flakes that ended mid-identifier: it named
        eight nodes the rung had just declared NOT the round's, and none of the two
        it blamed. A verdict that has to fit a budget says what it is blaming
        first.

        And if even that does not fit, the pytest tail is what goes
        (`VERDICT_TAIL_NOTE`), never the sentence. What is left is still over
        `DETAIL_MAX_CHARS` only when the named blame alone is that long — more
        nodes than `_name_ids` names — and its ids are in `data.failed_node_ids`.
        """
        head = f"{blame}\npytest failed ({_detail_counts(counts)})."
        text = f"{head} {trail}"
        room = DETAIL_MAX_CHARS - len(head) - len(VERDICT_TAIL_NOTE) - 1
        if len(text) > DETAIL_MAX_CHARS and room > 0:
            text = f"{head} {trail[:room].rstrip()}{VERDICT_TAIL_NOTE}"
        return text

    def _tests_failed(self, text: str, counts: dict, only: list[str] | None,
                      whole_suite_rerun_refused: dict | None = None, *,
                      node_ids: list[str] | None = None,
                      reconfirm_deadline: float | None = None,
                      file_red_tree: bool = True):
        """Judge a red run: whose failures are these?

        Since 2026-09-24 the rung PASSES when every failure is somebody
        else's — reproduced at the round's base with the diff absent, or
        passing a repeat run (flaky, #1196) — and records them
        (`pre_existing_failures`, `flaky_node_ids`) plus the `red-tree` item
        that now owns them. It used to fail with `external_blocker`: a red tree
        "is not a tree to land onto, the guardian would judge the promotion
        against a broken baseline". The guardian never runs pytest, and 85 of
        257 landings that week restarted nothing; what the refusal actually did
        was kill 157 rounds in a week, 21 of which ever landed.

        Three rules keep that from becoming a way round the gate:
          * a node is attributed by what it does AT BASE, not by which file it
            lives in. A node in a file the round touched is therefore probed too
            (#4649, which retired the rule that such a node was the round's
            without asking), by node id and in its own pytest run: a node the
            round ADDED cannot be selected at base, so it cannot reproduce there
            and stays the round's;
          * one new failure fails the rung, however many old ones sit beside
            it (the mixed case still records which ones are not the round's);
          * an INCONCLUSIVE base probe grants nothing — fail closed.

        A refused whole-suite re-run (`whole_suite_rerun_refused`, #3205) answers
        before any of that: the re-run that would have said which failure is whose
        did not happen, so nothing below can attribute these nodes and the rung
        says so in one named word plus the file list instead of guessing from a
        base probe it chose not to run.
        """
        refused = whole_suite_rerun_refused or {}
        if refused:
            return False, self._tests_verdict(refused["reason"], counts,
                                              refused["detail"]), refused["data"]
        tail = "\n".join(text.strip().splitlines()[-15:])
        node_ids = (list(node_ids) if node_ids is not None
                    else _failed_node_ids(text, self.worktree))
        # What the red set already knew before this rung probed anything: a node
        # attributed from it was confirmed by an earlier conclusive probe, while one
        # this rung's probe answered for the first time is a single base sample
        # (finding 4, `_confirm_for_filing`).
        known_red = _fresh_red_set_nodes(self, exclude_own=True)
        touched = self._touched_paths()
        # `own` is a fact about the diff, not a charge list: the nodes whose FILE
        # this round touched. Since #4649 they are asked the same question the
        # rest are — does this node also fail at base? — in a second, by-node
        # probe of the touched files. Before that they were left out of the only
        # batch there was, never probed, and prepended to `new`, which charged a
        # round for whatever red already sat in a file it had reason to edit:
        # round SM_20261127_200018 failed its `tests` rung on
        # `test_the_board_is_still_the_size_the_budget_was_calibrated_on`, whose
        # assertion is the LIVE vault's backlog file count, red on its own base,
        # in a file the round had every right to touch.
        own = [n for n in node_ids if n.split("::", 1)[0] in touched]
        elsewhere = [n for n in node_ids if n not in own]
        (base_failed, probe_note, conclusive, cached,
         unattributed_legs) = self._base_failures(elsewhere, own)
        # One rule for every node now, whichever probe answered for it.
        pre_existing = [n for n in node_ids if n in base_failed]
        _external, new = _classify_test_failure(node_ids, base_failed)
        # One run is one sample. The base probe above is a single invocation,
        # so a node that flickers clears it often enough to matter and lands
        # in `new`. Ask those nodes again before the wording commits to that.
        # Nodes the base probe DID reproduce never come here: their attribution
        # already exists, and re-running them spends minutes to repeat it.
        flaky: list[str] = []
        flaky_note = ""
        # Node ids only. An id with no `::` is a file pytest could not even
        # collect: repeating it re-runs a whole file to ask one question, and
        # an import or syntax error is deterministic far more often than an
        # assertion is. Such a failure stays the round's on the first sample.
        to_reconfirm = [n for n in new if "::" in n]
        reconfirm_skipped = False
        if to_reconfirm:
            # The re-ask's wall budget, shared (finding 1): what the serial re-ask
            # left, never more than the per-repeat timeout it always had. With too
            # little left the repeats are skipped and the nodes stay the round's —
            # the fail-closed reading `repeats off` already gives.
            deadline = (reconfirm_deadline if reconfirm_deadline is not None
                        else getattr(self, "_reask_deadline", None))
            left = (deadline - time.time()) if deadline is not None else REPEAT_TIMEOUT
            if left < REASK_MIN_CALL_S:
                reconfirm_skipped = True
                flaky_note = (f"reconfirm skipped: the re-ask's {_reask_budget():.0f}s "
                              f"wall budget is spent")
            else:
                flaky, flaky_note = _reconfirm_candidate_failures(
                    self.python, self.worktree, to_reconfirm,
                    repeats=int(_gate_cfg("test_repeat_runs", REPEAT_RUNS) or 0),
                    timeout=min(REPEAT_TIMEOUT, left),
                    env=self._child_env(isolate_home=True))
        data = {**counts, "failed_node_ids": node_ids,
                "base_probe": probe_note, "home": self.home_isolation,
                "red_set_cached": cached}
        if reconfirm_skipped:
            data["reconfirm_skipped"] = True
        if own:
            # Which failing nodes live in a file this diff touched — a fact about
            # the diff, not a charge list. Since #4649 the charge list is
            # `new_failures`, and a node named here may also sit in
            # `pre_existing_failures` because it reproduced at base.
            data["touched_failures"] = own
        if pre_existing:
            data["pre_existing_failures"] = pre_existing
        if flaky:
            # What was actually asked again, not everything that failed: a
            # node the base probe reproduced was never in the repeat batch.
            data["retried_node_ids"] = list(to_reconfirm)
            data["flaky_node_ids"] = list(flaky)
            new = [n for n in new if n not in flaky]
        # Every node still red when the retry finishes gets its own body stored
        # (item 2876): a node id names a test, it never says why the test is red,
        # and the 15-line pytest tail is the tail of the LAST file's output.
        # `data` is stored unclipped — `_clip_detail` runs on `detail` alone, at
        # one call site in `RungResult` — so the two budgets in
        # `_failure_excerpts` are the whole bound on this. Flaky nodes are
        # excluded: they passed the repeat run, and an error body beside a node
        # the rung calls a flicker is a body for a failure that is not red.
        red_nodes = [n for n in node_ids if n not in set(flaky)]
        excerpts = _failure_excerpts(text, red_nodes)
        if excerpts or red_nodes:
            unstored = unstored_failure_nodes(red_nodes, excerpts)
            data["failure_excerpts"] = excerpts
            data["failure_excerpts_chars"] = sum(len(v) for v in excerpts.values())
            if unstored:
                data["failure_excerpts_unstored"] = unstored
            said = (f"{len(excerpts)} of {len(red_nodes)} red node(s) kept their own "
                    f"failure excerpt ({data['failure_excerpts_chars']} chars, at most "
                    f"{FAILURE_EXCERPT_MAX_CHARS} each, {FAILURE_EXCERPTS_MAX_CHARS} in "
                    f"total) in the round's `failure_excerpts`")
            if unstored:
                # `_name_ids`, not a join: an id list in the verdict prose can
                # overflow the trail budget and cut the sentence a reader needs
                # (the #2726 rail, and #2726's own misdiagnosis, both began that
                # way). The full list is in `failure_excerpts_unstored`.
                said += (f"; the total left no room for {len(unstored)}: "
                         f"{_name_ids(unstored)}")
            probe_bodies = base_probe_excerpts_path(self.round_id)
            if probe_bodies is not None and probe_bodies.exists():
                said += f"; the base probe's own bodies are in `{probe_bodies.name}`"
            node_bodies = base_probe_node_excerpts_path(self.round_id)
            if node_bodies is not None and node_bodies.exists():
                # Every base-probe leg asks by node id now (#5254), so this is the
                # sidecar both legs write to, not only the touched files' one.
                said += (f"; the touched files' by-node probe wrote its bodies to "
                         f"`{node_bodies.name}`")
            data["failure_excerpt_note"] = said
        to_file = pre_existing if (pre_existing and conclusive and file_red_tree) else []
        if to_file:
            to_file, unconfirmed, confirm_note = self._confirm_for_filing(to_file, known_red)
            if unconfirmed:
                data["red_tree_unconfirmed"] = unconfirmed
                data["red_tree_confirm_note"] = confirm_note
        # The last pytest of the red path has run (finding 12): the backlog write,
        # the excerpts, the lineage read and the selection shadow need no lock.
        _release_tests_lock(self)
        red_item = self._file_red_tree(to_file) if to_file else None
        if red_item:
            data["red_tree_item"] = red_item
            if getattr(self, "item_id", None) and int(red_item) == int(self.item_id):
                # This round IS the red-tree item's round: the headline must not
                # tell it to leave its own contract alone.
                data["red_tree_item_is_own"] = True

        if node_ids and not new and conclusive:
            parts = []
            if pre_existing:
                parts.append(f"{len(pre_existing)} failure(s) PRE-EXISTING at base "
                             f"{self.base[:8]} (reproduced with this round's diff absent; "
                             f"not this change's"
                             + (f", tracked by item #{red_item}" if red_item else "")
                             + f"): {_name_ids(pre_existing)}")
            if flaky:
                parts.append(f"{len(flaky)} FLAKY (passed a repeat run): {_name_ids(flaky)}")
            lead = ("tests pass on this diff — " + "; ".join(parts) + f". {probe_note}"
                    + (f". {flaky_note}" if flaky_note else "") + ". ")
            # Only the count keys are dropped: they are already in `counts`. So
            # `failure_excerpts` rides onto the pass too, which is the point —
            # this is the branch an inherited red takes, and before item 2876 it
            # was the one branch where no pytest output reached disk at all.
            return self._tests_pass(counts, only, {**{k: v for k, v in data.items()
                                                      if k not in counts},
                                                   "_lead": lead})
        # What an inconclusive leg could not speak for. Until #5254 these ids
        # stayed in `new`, so a rung that said on its next line that it could not
        # attribute a failure still printed `all N failure(s) are new in this
        # round` — 18 rounds' `base_probe` notes read `timed out after 600s`
        # beneath exactly that headline, and SM_20261215_124344 lost #5218 on 4
        # such nodes. They are still charged — the verdict below fails the round, and
        # no node is excused by a timeout — but they are not `new`, and the rung says
        # which of the two it is reporting. Only an INCONCLUSIVE leg contributes: an
        # id a conclusive leg spoke for keeps that answer whichever other leg timed
        # out (#4649's rule, one level finer).
        unattributed = sorted({nid for leg in unattributed_legs for nid in leg["ids"]})
        if unattributed:
            data["unattributed_failures"] = unattributed
            # An id is attributed to at most one side. Leaving it in `new` as well
            # would have the rung name the same node both "the round's" and "nobody
            # could say", and `new_failures` is the list the red-tree item and the
            # review packet read as the round's own.
            gone = set(unattributed)
            new = [n for n in new if n not in gone]
        # Which non-answer the rung is reporting, in the words the round reads. A
        # timeout is the common one (item #5254: 17 of the 18 timed-out rungs), and
        # naming it is the difference between a round that re-runs its own suite to
        # ask whether the base is slow and one that guesses its diff is to blame.
        timed_out = any("timed out" in str(leg.get("note") or "")
                        for leg in unattributed_legs)
        why_no_answer = ("the base probe timed out" if timed_out
                         else "the base probe reached no verdict")
        if not conclusive and node_ids and not new:
            return False, self._tests_verdict(
                f"{len(unattributed)} of {len(node_ids)} failure(s) could not be "
                f"attributed to either side because {why_no_answer} — failing closed",
                counts, f"{probe_note}. {flaky_note}\n{tail[-600:]}"), data
        if unattributed:
            # Reached with some failures attributed and some not. `new` no longer
            # holds the unattributable ids, so the headline has to give both counts
            # or the round reads a smaller number than it is charged for — and a
            # number this rung has not attributed must never be called the round's.
            if new:
                data["new_failures"] = sorted(new)
            return False, self._tests_verdict(
                f"{len(new)} failure(s) are this round's own, and "
                f"{len(unattributed)} could not be attributed to either side because "
                f"{why_no_answer}",
                counts, probe_note), data
        if flaky:
            # Some failures flickered and some did not: the round still owns
            # the ones that failed every repeat. Only the flaky ones come out of
            # the count, so the number the round reads is the number it caused.
            data["new_failures"] = new
            return False, self._tests_verdict(
                f"{len(new)} of {len(node_ids)} failures are new in this round "
                f"({_name_ids(new)}); {len(flaky)} passed a repeat run and are FLAKY "
                f"({_name_ids(flaky)})",
                counts, f"{probe_note}. {flaky_note}\n{tail[-600:]}"), data
        if node_ids and pre_existing:
            data["new_failures"] = new
            return False, self._tests_verdict(
                f"{len(new)} of {len(node_ids)} failures are new in this round "
                f"({_name_ids(new)}); the rest predate it "
                f"({_name_ids(pre_existing)} — not yours"
                + (f", tracked by item #{red_item}" if red_item else "") + ")",
                counts, f"{probe_note}\n{tail[-600:]}"), data
        # Nothing reproduces at base: every failure is this round's. Say so
        # in the same field the mixed case uses, so a reader of the report
        # never has to infer the delta from its absence — and name the
        # failures in the detail itself, ahead of the pytest tail. On
        # 2026-09-13 this branch returned only `tail[-900:]`, which began
        # mid-name; round SM_20260913_165927 (#472) never saw its twelve real
        # failures, invented a test file that exists nowhere, and filed
        # blocker #1093 against the gate for it.
        data["new_failures"] = new
        if node_ids:
            return False, self._tests_verdict(
                f"all {len(node_ids)} failure(s) are new in this round "
                f"({_name_ids(node_ids)})",
                counts, f"{probe_note}\n{tail[-600:]}"), data
        # Nothing named a node — but the retry may still know WHICH file it could
        # not judge, and naming that is the difference between a verdict a reader
        # can act on and the sentence that finished SM_20261018_013732 (#2932).
        # `_run_suite` records a retried file whose own invocation exited non-zero
        # having collected nothing, which is a pytest usage error or a crash, not a
        # green suite; and the tokens the parser refused outright, which is what a
        # captured-log fragment leaves behind (#2999).
        unjudged = [str(f) for f in (counts.get("serial_retry_no_verdict") or [])]
        if unjudged:
            return False, self._tests_verdict(
                f"the serial retry of {_name_ids(unjudged)} exited non-zero having "
                f"collected nothing, so those files got no verdict",
                counts, f"{tail[-900:]}\n{probe_note}"), data
        return False, self._tests_verdict(
            "pytest's output named no failing node, so this rung cannot say which tests broke",
            counts, f"{tail[-900:]}\n{probe_note}"), data

    def rung_review(self):
        """A second reader grades the diff against the item's clauses.

        Fails closed in every direction that matters: an unreachable grader is
        `external_blocker` (the engine, not the diff — the item keeps its
        attempt), never a pass; a third refusal in one round is refused
        without asking the model again; and a clause the grader marks `met`
        without evidence is downgraded in Python. Only a round with no item
        bound records a skip, because there is no contract to grade against.

        Three rules from 2026-09-11, when every review-gated round aborted
        and none of the refusals had reached the model (see `state.py`'s
        gate marker for how one gate became two):

        - **An attempt is a graded refusal of a distinct commit.** A grader
          timeout is the engine's problem and spends nothing; the same head
          refused twice is one refusal, delivered twice — the second gate of a
          duplicated pair, or a model that re-gated without committing. That
          case is answered from the ledger without a grading turn.
        - **The grader reads a detached checkout of the commit, never the
          working tree.** The second review of #578 caught a test file
          mid-write and graded a head the author had already moved past.
        - **The event carries `head`**, so `backlog.review_disagreement` can
          tell two refusals of one commit from two refusals of two.
        """
        ctx = self._review_prepare()
        if isinstance(ctx, tuple):
            # Answered without a grading turn (no item, reuse, same head,
            # exhausted). A prefetch cannot normally exist here — its own
            # prepare would have answered the same way — but if the ledger
            # moved under it, its grade answers a question nobody is asking.
            self._discard_review_prefetch("the rung answered without grading")
            return ctx
        from scripts.automod import backlog as _B
        from scripts.automod import review as RV
        contract, head, attempt = ctx["contract"], ctx["head"], ctx["attempt"]
        changed, changed_tests, pre = ctx["changed"], ctx["changed_tests"], ctx["pre"]
        # Said out loud in whatever this rung returns, so a PASS that leaned on a
        # demoted finding and a PASS with nothing to demote are two different
        # sentences in `gate.json` and in the landing report, not one identical
        # "5 met of 5". Empty string when the round does not edit the checker.
        honesty_note = str(ctx.get("honesty_note") or "")
        honesty_suffix = f" [honesty: {honesty_note}]" if honesty_note else ""
        test_counts = next((r.data for r in self.report.rungs if r.name == "tests"), {}) or {}
        # Failures the tests rung passed over because they predate the round:
        # the grader is told, and a `met` that leans on one does not stand.
        pre_existing_failures = [str(n) for n in (test_counts.get("pre_existing_failures") or [])]
        rung_started = time.time()
        bundle, concurrent, discarded = self._take_review_prefetch(ctx, pre_existing_failures)
        if bundle is None:
            started = time.time()
            snapshot, snap_note = self._review_snapshot(head)
            try:
                bundle = self._review_call(ctx, snapshot, snap_note, started,
                                           test_counts=test_counts,
                                           pre_existing_failures=pre_existing_failures)
            except BaseException:
                self._drop_snapshot(snapshot)
                raise
        res, snapshot, started = bundle["res"], bundle["snapshot"], bundle["started"]
        grade_root, base_event = bundle["grade_root"], bundle["base_event"]
        if res.get("late_verdict"):
            # Read after the client's clock ran out (finding 1): the row says how
            # late, so the scorecard can count verdicts the rung used to discard.
            base_event["late_verdict"] = res["late_verdict"]
        # Two grades of one head in hand: how the grader agreed with itself (finding
        # 9), recorded and never acted on.
        prev, self._discarded_verdict = self._discarded_verdict, None
        if prev and not concurrent and res.get("ok"):
            agreement = RV.self_agreement(prev["structured"], res.get("structured"),
                                          first_session=prev["session_id"])
            if agreement:
                base_event["self_agreement"] = agreement
        # Whether the grade ran beside the tests rung, on every review row and
        # in the rung data, so the scorecard can tell the two paths apart and
        # a discarded prefetch says why.
        base_event["review_concurrent"] = concurrent
        if concurrent:
            base_event["rung_wait_s"] = round(time.time() - rung_started, 1)
        if discarded:
            base_event["review_prefetch_discarded"] = discarded
        concurrency = {"review_concurrent": concurrent,
                       **({"review_prefetch_discarded": discarded} if discarded else {})}
        # The tree the grader's citations are validated against, recorded so a
        # refusal states what it graded: the round that was refused on
        # `agent_mcp/facts.py:520-540` (a write path, not a test) and a landing
        # at `08a4f4f0` (not an object) left no way for the next reader to
        # re-run either check.
        validated = {"review_validated_head": head, "review_validated_worktree": str(grade_root),
                     **concurrency}
        parsed = None
        try:
            if not res["ok"]:
                # Three waits, one outcome — nobody's diff failed, so no attempt is
                # spent — but a reader must tell them apart (#4562; 2026-12-24): a
                # person's hold, a grader that ran out of clock (it was never
                # unreachable: 34 of 35 timed-out graders went on to a verdict), and
                # a backend that really did not answer.
                kind = RV.review_blocker_kind(res)
                S.append_event({**base_event, "ok": False, "blocking": False,
                                "error": str(res.get("error") or "")[:400],
                                **({"blocker_kind": kind} if kind else {}),
                                **({"operator_hold": res["operator_hold"]}
                                   if res.get("operator_hold") else {}),
                                **({"late_verdict": res["late_verdict"]}
                                   if res.get("late_verdict") else {})})
                return False, (f"review could not run: {res.get('error')} — the grader, not the "
                               f"diff; neither the item's attempt nor a review attempt is spent"), {
                                   "external_blocker": True, "external_failures": [],
                                   "external_reason": RV.REVIEW_EXTERNAL_REASONS.get(
                                       kind, "grader unreachable"),
                                   **({"blocker_kind": kind} if kind else {}),
                                   "retry_after_s": RV.review_retry_after_s(kind),
                                   "review_session": res.get("session_id"), **concurrency}
            parsed = RV.parse_review(res["structured"], worktree=grade_root,
                                     changed_tests=changed_tests, n_clauses=len(contract["clauses"]),
                                     # A suite-level or unchanged-test `met`
                                     # stands only on a green tests rung. Read
                                     # off the REAL rung even when the grade
                                     # ran beside it: that is what makes the
                                     # prefetch safe to join.
                                     tests_passed=any(r.name == "tests" and r.ok
                                                      for r in self.report.rungs),
                                     changed_paths=changed,
                                     # Every commit the grader cites is asked of
                                     # the round's own repo, and the `def test_`
                                     # delta the round really added is the
                                     # deterministic answer to "this diff adds
                                     # no test".
                                     repo=self.live,
                                     added_tests=RV.def_test_delta(grade_root, self.base, changed),
                                     pre_existing_failures=set(pre_existing_failures),
                                     # The clause texts THIS grader was shown — the
                                     # same list `RV.grade` is handed as
                                     # `contract["clauses"]` and the second reader as
                                     # `clauses=` below — so a note quoting a literal
                                     # its own contract named is corroborated by the
                                     # input, not invented (#2567).
                                     clause_texts=contract["clauses"],
                                     # Finding 7 (2026-12-24): the tests rung's own
                                     # per-node results, where this process ran it, so
                                     # a `met` stands on a node that PASSED there. A
                                     # reused rung has no reports here and is not judged.
                                     node_results=RV.junit_node_results(
                                         list(getattr(self, "junit_reports", []) or [])))
            if parsed and parsed.get("test_honesty"):
                proof_outcomes = self._run_finding_proofs(parsed["test_honesty"],
                                                          grade_root=grade_root)
                parsed["proof_outcomes"] = proof_outcomes
                parsed["proof_demotions"] = [
                    {"file": outcome["finding"].get("file"),
                     "reason": outcome["demotion_reason"]}
                    for outcome in proof_outcomes if outcome["demotion_reason"]]
        finally:
            self._drop_snapshot(snapshot)
        tree_note = (f" (citations validated against {head[:8] or 'the working tree'} "
                     f"in {grade_root})")
        # The sha citation rail's standing rule speaks in the same field as the
        # honesty one (#2494), for the same reason: a review that PASSED with the
        # rail stood down has to say so on the row, or "met 5 of 5" here is
        # byte-identical to a review the rail agreed with. Recomputing
        # `honesty_suffix` after the merge is what puts it in the rung's own
        # detail as well as in `gate.json`, so the demotion reaches the landing
        # report and not only the ledger.
        citation_note = str((parsed or {}).get("citation_note") or "")
        if citation_note:
            honesty_note = f"{honesty_note} | {citation_note}" if honesty_note else citation_note
            honesty_suffix = f" [honesty: {honesty_note}]"
        if parsed and parsed.get("unreliable"):
            # The grader's own evidence is not in the tree it was handed, so
            # this text is not a judgment of the diff: it is the same shape as
            # an unreachable grader, and it spends no attempt (#1442).
            reasons = "; ".join(parsed["unreliable"])
            S.append_event({**base_event, "ok": False, "blocking": False,
                            "unreliable": parsed["unreliable"],
                            # The clause entries carry their own
                            # `citation_unresolved` markers, so the record shows
                            # WHICH citation failed, not just that one did.
                            "clauses": parsed["clauses"],
                            "error": f"review unreliable: {reasons}"[:400],
                            "session_id": res.get("session_id"),
                            "seconds": round(time.time() - started, 1)})
            return False, ("review is unreliable"
                           f"{tree_note}: the findings cite evidence that does not exist where "
                           f"the grader said it looked — {reasons}. The item keeps its attempt and "
                           f"no review attempt is spent; gate again (the grader may answer) and "
                           f"report the citation if it repeats"), {
                               "external_blocker": True, "external_failures": [],
                               "external_reason": "grader cited evidence not in the graded tree",
                               "retry_after_s": 120,
                               "review_unreliable": parsed["unreliable"],
                               "review_session": res.get("session_id"), **validated}
        if parsed is None:
            S.append_event({**base_event, "ok": False, "blocking": False,
                            "error": "structured review unusable"})
            return False, "review returned an unusable object; the item keeps its attempt", {
                "external_blocker": True, "external_failures": [],
                "external_reason": "grader returned an unusable object",
                "retry_after_s": 120,
                "review_session": res.get("session_id"), **concurrency}
        if parsed.get("clauses_unreadable"):
            unread = parsed["clauses_unreadable"]
            keys = ", ".join(unread.get("keys") or []) or "(no readable keys on any entry)"
            S.append_event({**base_event, "ok": False, "blocking": False,
                            "error": f"review clause entries unreadable: {unread['entries']} "
                                     f"entries, no usable 1-based `clause` index; "
                                     f"keys on them: {keys[:300]}"})
            # The synthesized "not addressed by the grader" partials are a
            # statement about the grader's key names, not about the diff. On
            # SM_20260916_032218, SM_20260922_100227 and SM_20260924_104224
            # refusing on them spent an attempt of two on rounds the second
            # reader had actually approved, and told the author to change code
            # that was already graded `met`. An unreadable verdict is the same
            # kind of event as the unusable object above: the rail failed, so
            # nothing is charged and nothing is named for the author to change.
            why = (f"review verdict could not be read: {unread['entries']} clause entries "
                   f"came back and none carried a usable 1-based `clause` index (keys found "
                   f"on them: {keys[:300]}); no clause was graded, so this is the grading "
                   f"rail and not a judgment of the diff — gate again; the item keeps its "
                   f"attempt")
            return False, why, {
                "external_blocker": True, "external_failures": [],
                "external_reason": "grader's clause entries carried no usable clause index",
                "retry_after_s": 120,
                "review_session": res.get("session_id"), **concurrency}
        amendments = contract.get("amendments") or []
        decision = RV.decide_with_entries(parsed, pre, amendments=amendments,
                                          attempt=attempt,
                                          policy=RV.seams_policy())
        kind, findings = decision["kind"], decision["findings"]
        # #1903: a block is the expensive verdict this rung makes — it spends
        # one of a round's two review attempts and buys a whole implementer
        # run — so it may be put to a second, demote-only reader. Under the
        # shipped policy (off) that is `not_asked` with reason `policy_off`,
        # no reader is called, and none of the `review_confirm*` fields below
        # is written: the rung behaves exactly as it did before this line.
        confirm = self._review_confirm(contract, decision)
        confirm_fields = ({} if not confirm["policy_on"] else {
            "review_confirm": confirm["outcome"],
            "review_confirm_reason": confirm["reason"],
            "review_confirm_votes": [{**v, "entry": str(v.get("entry") or "")[:200]}
                                      for v in confirm["votes"]]})
        # #2017 shadow: the vote and what it cost are recorded, and nothing
        # below acts on it. `overturned` is the one name every branch reads, so
        # a shadow overturn cannot reach the pass path by a second spelling.
        shadow = confirm.get("mode") == RV.CONFIRM_SHADOW
        if shadow:
            confirm_fields["review_confirm_mode"] = RV.CONFIRM_SHADOW
            confirm_fields["review_confirm_seconds"] = round(
                float(confirm.get("seconds") or 0.0), 1)
        overturned = confirm["outcome"] == RV.OVERTURNED and not shadow
        # #5424: when one head has two grades that disagree (one pass, one
        # refuse), the refusal whose paired grade passed is a grader defect,
        # not a judgment of the diff. Return it as an external blocker that
        # spends no review attempt, bounded per head — repeated disagreements
        # on the same unchanged head are answered from the ledger row the
        # first one wrote. The cause class `grader_defect` and the corpus case
        # `cite-SM_20260912_045638-c5-missing_node_file` are declared here so
        # the landing's `promoted` row can name them (#4281). This check runs
        # BEFORE the normal event is recorded so the row the ledger holds is
        # the blocker, not a charged refusal.
        sa = base_event.get("self_agreement") or {}
        if not sa.get("decision_agrees", True) and not overturned:
            prior_rows = [e for e in S.read_events(limit=RV.REVIEW_LEDGER_SCAN)
                          if e.get("round_id") == self.round_id]
            if RV.disagreement_blocker_on_head(prior_rows, head) is None:
                S.append_event({**base_event, "ok": False, "blocking": False,
                                "external_blocker": True,
                                "blocker_kind": RV.BLOCKER_GRADER_DISAGREEMENT,
                                "cause_class": "grader_defect",
                                "cause_rows": ["cite-SM_20260912_045638-c5-missing_node_file"],
                                "self_agreement": sa,
                                "error": "grader disagreed with itself on this head"})
                return False, (f"review: the grader disagreed with itself on this head "
                               f"{head[:8]} — one grade passed, one refused — so this is a "
                               f"grader defect, not a judgment of the diff. No review attempt "
                               f"is spent; gate again or abort and report (cause class "
                               f"grader_defect, case cite-SM_20260912_045638-c5-missing_node_file)"), {
                               "external_blocker": True, "external_failures": [],
                                "external_reason": RV.REVIEW_EXTERNAL_REASONS[
                                    RV.BLOCKER_GRADER_DISAGREEMENT],
                                "blocker_kind": RV.BLOCKER_GRADER_DISAGREEMENT,
                                "cause_class": "grader_defect",
                                "cause_rows": ["cite-SM_20260912_045638-c5-missing_node_file"],
                                "self_agreement": sa,
                                "retry_after_s": RV.review_retry_after_s(
                                    RV.BLOCKER_GRADER_DISAGREEMENT),
                                "review_session": res.get("session_id"), **validated}
            # A prior disagreement blocker on this unchanged head answers the
            # next gate from the ledger: no new blocker fires and no attempt
            # is spent, but the round is not told to re-grade the same head.
            return False, (f"review: the grader already disagreed with itself on this exact "
                           f"commit {head[:8]} — one grade passed, one refused — and nothing "
                           f"has been committed since. No review attempt is spent; the paired "
                           f"grades are on the ledger"), {
                           "external_blocker": True, "external_failures": [],
                            "external_reason": RV.REVIEW_EXTERNAL_REASONS[
                                RV.BLOCKER_GRADER_DISAGREEMENT],
                            "blocker_kind": RV.BLOCKER_GRADER_DISAGREEMENT,
                            "self_agreement": sa,
                            "review_same_head": True,
                            "review_session": res.get("session_id"), **validated}
        # An overturned block is recorded as the pass it became, because
        # `blocking` is the field `_review_prepare`'s walk counts to charge an
        # attempt: this row says `blocking: false`, so the round's spent count
        # is exactly what it was before this grading turn.
        recorded = "pass" if overturned else kind
        S.append_event({**base_event, "ok": True, "premise": parsed["premise"],
                        "clauses": parsed["clauses"], "test_honesty": parsed["test_honesty"],
                        "seams_unverified": [s["seam"] if isinstance(s, dict) else s
                                             for s in parsed["seams_unverified"]],
                        "seams_untestable": [s["seam"] for s in parsed["seams_unverified"]
                                             if isinstance(s, dict)
                                             and not s.get("testable_before_landing", True)],
                        # The whole judgment per seam. The two lists above
                        # lose `actionable_in_round` and `same_as_prior`, so
                        # re-deciding a recorded review had to guess them.
                        "seams": [s for s in parsed["seams_unverified"] if isinstance(s, dict)],
                        "downgraded": parsed["downgraded"], "summary": parsed["summary"],
                        "amendments_ok": parsed.get("amendments_ok", True),
                        "amendments_note": parsed.get("amendments_note", ""),
                        "blocking": recorded != "pass", "kind": recorded,
                        "findings": findings[:2000],
                        # #2017: the entry list itself. `findings` is capped at
                        # 2000 characters and 118 of 365 recorded blocks ran past
                        # it, so a reader re-splitting the text lost entries; the
                        # list is the decision's own and the cap does not touch it.
                        "blocking_entries": [
                            {"text": str(e.get("text") or "").strip(), "kind": e.get("kind")}
                            for e in (decision.get("blocking") or [])],
                        **confirm_fields})
        # Decided on the PRE-confirmation kind: ratifying an amendment is the
        # first reader's call about the contract, and a demote-only vote on a
        # clause entry is not a second vote on it. (`amendment_refused` is one
        # of the never-ask reasons anyway, so a refusal holding a refused
        # amendment is never put to the reader at all.)
        self._settle_amendments(amendments, parsed, kind)
        # The verdicts ride the refusal rows as they ride the pass row (#2448).
        # `gate.json` is the artifact a round is told to read to explain its own
        # refusal, and until now the rows that refused it were the only ones
        # saying nothing about the clauses: `SM_20261008_232856` aborted with
        # "clause 4 is not satisfied as written" 26 seconds after both its
        # attempts graded all five clauses `met`, and no verdict in the file it
        # cited contradicted the sentence.
        if kind == "unsound":
            return False, f"review: premise unsound{tree_note} — {findings}", {
                "review_premise_unsound": True, "review_summary": findings[:800],
                "clauses": parsed["clauses"],
                "review_session": res.get("session_id"),
                **({"proof_outcomes": parsed["proof_outcomes"],
                    "proof_demotions": parsed["proof_demotions"]}
                   if parsed.get("proof_outcomes") else {}),
                **confirm_fields, **validated}
        if kind == "retry" and not overturned:
            contract_refusal = any(c.get("verdict") == "unsatisfiable" for c in parsed["clauses"])
            if contract_refusal:
                nxt = ("this refusal spends no attempt — amend the unsatisfiable clause(s) "
                       "with automod_amend_clause, fix anything else it names, commit if "
                       "needed, and gate again")
                shown = f"{attempt - 1}/{RV.REVIEW_MAX_PER_ROUND} spent"
            else:
                nxt = ("fix what it names, commit, and gate again"
                       if attempt < RV.REVIEW_MAX_PER_ROUND else
                       "abort and report — the item comes back with these findings and your branch")
                shown = f"{attempt}/{RV.REVIEW_MAX_PER_ROUND}"
            # The sentence and the charged attempt are the ones this rung
            # produces with the policy off, byte for byte: a second reader that
            # upheld the finding adds a recorded vote, never a softer refusal
            # and never a second attempt.
            proof_detail = ""
            if parsed.get("proof_demotions"):
                proof_detail = (f" — proof demotions: "
                                f"{len(parsed['proof_demotions'])} finding(s) demoted to advisory "
                                f"(missing, unexecutable, timed-out, over-cap, or non-reproducing proof)")
            return False, (f"review sent it back ({shown}; {nxt}){tree_note}: {findings}"
                           f"{honesty_suffix}{proof_detail}"), {
                "review_retry": True, "review_findings": findings[:1500],
                "review_attempt": attempt, "review_session": res.get("session_id"),
                "clauses": parsed["clauses"],
                "honesty_note": honesty_note,
                **({"proof_outcomes": parsed["proof_outcomes"],
                    "proof_demotions": parsed["proof_demotions"]}
                   if parsed.get("proof_outcomes") else {}),
                **confirm_fields, **validated}
        # On a PASS, record the grader's `post_landing` clauses onto the item.
        # Written here rather than by the implementer because it is a fact the
        # grader established about a change that is about to land, not a claim
        # the author made about its own work.
        marked: list[int] = []
        for c in parsed["clauses"]:
            if c["verdict"] != "post_landing":
                continue
            try:
                if _B.mark_clause_post_landing(self.item_id, int(c["clause"]),
                                               note=c.get("note") or "",
                                               round_id=self.round_id):
                    marked.append(int(c["clause"]))
            except Exception as exc:  # noqa: BLE001 — a mark is not the gate
                print(f"[warn] could not mark clause {c['clause']} post_landing: {exc}")
        if marked:
            S.append_event({"event": "gate", "round_id": self.round_id,
                            "rung": "review", "ok": True, "skipped": False,
                            "post_landing_clauses": marked, "item_id": self.item_id,
                            "detail": "clauses marked observable only after landing"})
        # Everything a pass did not refuse on is still something the grader
        # said. It goes onto the item — the prompt promises the grader an
        # untestable seam is recorded there — and into the rung data, so
        # `gate.json` and the landing report carry it too.
        advisory_seams = [s["seam"] if isinstance(s, dict) else str(s)
                          for s in parsed["seams_unverified"]]
        advisory_findings = [f"{h['file']}:{h['line']}: {h['problem']}"
                             for h in list(pre) + list(parsed["test_honesty"])]
        try:
            _B.note_review_advisories(self.item_id, self.round_id,
                                      advisory_seams, advisory_findings)
        except Exception as exc:  # noqa: BLE001 — a note is not the gate
            print(f"[warn] could not record review advisories: {exc}")
        # A pass the first reader refused and the second one retired has to
        # read differently in `gate.json` and in the landing report from one
        # nobody refused, the same way an honesty-demoted pass does: two
        # identical "met 5 of 5" sentences would hide which one cost a vote.
        overturn_note = ""
        if overturned:
            overturn_note = (f" — every blocking entry was retired by the second reader"
                             f" ({confirm['reason'][:200]}); no review attempt spent")
        # `self._record` writes the rung's data dict onto the round's `gate` row, and
        # `_contract_provenance` adds WHICH contract that row graded: a round that
        # graded carried-over or mark-recovered clauses has to read differently in
        # the ledger from one that graded the item's live text, because the
        # post-landing check #4483 owes is exactly that difference.
        proof_detail = ""
        if parsed.get("proof_demotions"):
            proof_detail = (f" — proof demotions: "
                            f"{len(parsed['proof_demotions'])} finding(s) demoted to advisory "
                            f"(missing, unexecutable, timed-out, over-cap, or non-reproducing proof)")
        return True, (f"review: {RV.summarize_clauses(parsed)} of {len(contract['clauses'])} "
                      f"clause(s); {parsed['summary'][:160]}{honesty_suffix}{overturn_note}{proof_detail}"), \
            self._contract_provenance({
                          "review_session": res.get("session_id"),
                          "clauses": parsed["clauses"], "review_attempt": attempt,
                          "n_clauses": len(contract["clauses"]),
                          "post_landing_clauses": marked,
                          "advisory_seams": advisory_seams,
                          "advisory_findings": advisory_findings,
                          "honesty_note": honesty_note,
                          "amendments_ratified": [a.get("clause") for a in amendments],
                          **({"proof_outcomes": parsed["proof_outcomes"],
                              "proof_demotions": parsed["proof_demotions"]}
                             if parsed.get("proof_outcomes") else {}),
                          **confirm_fields, **validated}, contract)

    def _review_confirm(self, contract: dict, decision: dict, *,
                        run_grader_fn=None) -> dict:
        """Put a grader-judgement block to a second, demote-only reader (#1903).

        Thin wiring only: `RV.confirm_plan` decides whether this refusal is
        askable and with which of its own blocking entries, `RV.confirm_reader`
        asks about one entry at a time, `RV.confirm_refusal` folds the votes
        into `overturned` / `upheld` / `not_asked`. Every rule lives there, so
        the same functions answer the same question for
        `review_tools replay-confirm`, which runs them over recorded events
        with an injected reader instead of a live model.

        The reader is shown the round's own diff against the round's base, read
        here rather than from the grader's snapshot: that checkout is released
        before the decision is made (`_drop_snapshot` in the `finally` above),
        and the worktree is at the head the grader graded.

        A failure here must never be a new refusal, so it is not allowed to be
        one: nothing outside `RV.confirm_refusal`'s fail-closed reading can
        change a verdict, and an exception from the reader upholds the entry.
        """
        from scripts.automod import review as RV, secondary_reader as _SR
        # Normalised here as well as in `confirm_policy`: whatever that returns
        # — a state, a legacy bool, something unexpected — resolves to one of
        # the three states, and anything unrecognised is off.
        mode = RV.confirm_policy_state(RV.confirm_policy())
        on = mode != RV.CONFIRM_OFF
        plan = RV.confirm_plan(decision["kind"], decision["blocking"], confirm_on=on)
        if not plan["ask"]:
            return {"policy_on": on, "mode": mode, "outcome": RV.NOT_ASKED,
                    "reason": plan["reason"], "votes": [], "asked": 0, "seconds": 0.0}
        started = time.monotonic()
        diff, truncated = RV.diff_text(self.worktree, self.base)
        reader = RV.confirm_reader(round_id=self.round_id, item_id=self.item_id,
                                   clauses=list(contract["clauses"]), diff=diff,
                                   diff_truncated=truncated, run_grader_fn=run_grader_fn or _SR.confirm_engine_fn())
        verdict = RV.confirm_refusal(decision, plan, reader=reader)
        return {"policy_on": on, "mode": mode, **verdict,
                "seconds": time.monotonic() - started}

    #: The acceptance contract THIS gate run is graded on, filled by its first
    #: `_gate_contract` read and returned by every later one. None until that read.
    _pinned_contract: dict | None = None

    #: The item's latest `backlog_retriage` row when that mark voided its
    #: confirmation; `{}` when nothing voided it, which is the case that must stay
    #: a plain contract failure. Read once by `_voiding_mark_data`.
    _voiding_mark: dict | None = None

    def _gate_contract(self) -> dict:
        """This run's acceptance contract: read once, then pinned for the whole run.

        `item_contract` reads the ledger and the item file LIVE, and one gate run
        asked it twice: preflight, then the review rung eight rungs and up to ~40
        minutes later. SM_20261121_105002 is what that costs — preflight recorded
        `clauses: 4`, a `backlog_retriage` mark landed at 11:54:36 between the two
        reads, and the review rung refused a round that had already spent an
        attempt on an item whose contract a window it did not open had just
        emptied. So the first read fixes the text and every later read returns
        it; carrying forward is safe in the other direction too, because a
        RE-confirmed item with new clauses wins and this run gets graded on the
        newer text.

        When a later live read comes back empty the pinned clauses are returned
        with `contract_source: "carried_over"`, so the review ledger row records
        what the round was graded on instead of one rung's reading of an item
        file that moved mid-run. When the FIRST read is the empty one — the shape
        `_regate_after_move` inherits, since a re-gate is a new process and can
        pin nothing — the clauses come from the voiding mark's
        `previous_clauses`: the text the steward itself stored as what the item's
        last `confirmed` verdict published. A mark that stored none leaves the
        contract empty, which is the refusal both call sites then book.
        """
        from scripts.automod import review as RV
        live = RV.item_contract(self.item_id)
        if live["clauses"]:
            self._pinned_contract = live
            live["contract_source"] = "live"
            return live
        if self._pinned_contract and self._pinned_contract["clauses"]:
            # Only a contract that ORIGINATED as a live read becomes
            # `carried_over` here. In a re-gate the pinned one was itself
            # recovered from the mark, and relabelling it would say "the item
            # still had these clauses when preflight looked" about text that came
            # from the voiding row — the distinction the ledger check needs.
            if str(self._pinned_contract.get("contract_source") or "live") == "live":
                self._pinned_contract["contract_source"] = "carried_over"
            return self._pinned_contract
        mark = self._voiding_mark_data()
        recovered = [str(c) for c in (mark.get("previous_clauses") or []) if str(c).strip()]
        if recovered:
            contract = {"clauses": recovered, "amendments": [],
                        "contract_source": "retriage_mark",
                        "retriage_mark": {"ts": str(mark.get("ts") or ""),
                                          "unit": str(mark.get("unit") or ""),
                                          "verdict": str(mark.get("verdict") or "")}}
            self._pinned_contract = contract
            return contract
        self._pinned_contract = live
        return live

    #: The module-level `contract_void_mark`, reachable from a `Gate` for the tests
    #: and callers that hold one. ONE implementation, not two.
    contract_void_mark = staticmethod(contract_void_mark)

    def _voiding_mark_data(self) -> dict:
        """This round's voiding mark, read once and cached. See `contract_void_mark`."""
        if self._voiding_mark is None:
            # `S.LEDGER_PATH` read here, not a per-`Gate` field: `Gate` takes no
            # ledger in its signature, and the re-gate caller in `promote.py` has
            # no `Gate` at all — both must ask the same file or the two callers of
            # `contract_void_mark` can disagree about which mark voided an item.
            self._voiding_mark = self.contract_void_mark(self.item_id,
                                                         ledger=S.LEDGER_PATH)
        return self._voiding_mark

    def _contract_void_data(self) -> dict:
        """Ledger keys booking an empty-contract refusal as an infra one (#4483).

        A mark this round never opened is an outside event, so the refusal carries
        `external_blocker: True` plus `retriage_mark_ts` — the key `land_failed`
        already uses for an external block (#3504) — which is what lets
        `_regate_after_move` charge no review attempt and a reader see WHAT
        emptied the contract instead of inferring it from the wall clock. An item
        never confirmed gets NEITHER key and keeps its attempt: #4458's own `gate`
        row is the counter-example that had to stay, `verdict: confirmed` with
        zero `backlog_retriage` rows in the ledger, so an empty contract there is
        that item's own contract failure and must still cost it.
        """
        voided = self._voiding_mark_data()
        if not voided:
            return {}
        return {"external_blocker": True, "retriage_mark_ts": str(voided.get("ts") or ""),
                "contract_source": "retriage_mark"}

    def _contract_provenance(self, data: dict, contract: dict) -> dict:
        """Say on a grading row WHICH contract was graded, and why.

        `clauses` alone cannot tell "graded the item's live clauses" from "graded
        the 4 the voiding mark preserved" or "graded the 4 preflight read"; the
        post-landing ledger check #4483 owes has to tell them apart from the row.
        Silence means the ordinary case — a live contract read this very rung —
        so nothing about a normal round's row changes.
        """
        source = str(contract.get("contract_source") or "")
        if not source or source == "live":
            return data
        data["contract_source"] = source
        mark = contract.get("retriage_mark") or self._voiding_mark_data()
        ts = str((mark or {}).get("ts") or "")
        if ts:
            data["retriage_mark_ts"] = ts
        return data

    def _review_prepare(self):
        """Everything the review rung decides before it asks a grader.

        Returns the rung's finished answer as a `(ok, detail, data)` tuple
        when no grading turn is owed — no item, no clauses, the hard cap, a
        reused patch-id, the same head refused, the per-head void ceiling
        (#3619), the attempt cap — or else a
        dict of what a grade and its judgment need. Appends no ledger event
        and spends nothing, so the prefetch beside the tests rung can call it
        and the rung can call it again: the one write, orphaning another
        round's stale amendments, is idempotent.
        """
        if not self.item_id:
            return True, "SKIPPED (no backlog item bound to this round — no contract to grade)", {
                "skipped": True, "reason": "no item"}
        from scripts.automod import backlog as _B
        from scripts.automod import review as RV
        # Before the contract is read: an amendment another round left
        # pending was never ratified, so it is not part of the contract this
        # round is graded on. Best effort — the filter below is what keeps a
        # stale one from reopening the cap even if this write fails.
        try:
            _B.orphan_stale_amendments(self.item_id, self.round_id)
        except Exception as exc:  # noqa: BLE001 — bookkeeping, not the verdict
            print(f"[warn] could not orphan stale amendments: {exc}")
        contract = self._gate_contract()
        if not contract["clauses"]:
            voided = self._voiding_mark_data()
            return False, (f"item #{self.item_id} has no acceptance clauses"
                           + (f"; its confirmation was voided by the backlog_retriage mark "
                              f"at ts={voided['ts']}, and that mark carried no "
                              f"previous_clauses to grade instead" if voided else "")), {
                "item_id": self.item_id, **self._contract_void_data()}
        contract = {**contract, "amendments": [
            a for a in (contract.get("amendments") or [])
            if str(a.get("round_id") or "") == str(self.round_id)]}
        # The commit the gate TESTED, which preflight pinned on the report (and
        # `land` reads back), before the live worktree's HEAD: a commit the author
        # made mid-gate is a head this gate never tested, and grading it would pass
        # a review over untested code (finding 12, 2026-12-24).
        head = self.report.head or W.head(self.worktree) or ""
        # The whole live ledger, not its newest 1,000 rows (21-48 h of ledger in the
        # week to 2026-12-23): a round re-gated after a long hold lost its own prior
        # reviews and its patch-id reuse (finding 12). `read_events` slices a cached
        # decode, so the window costs nothing.
        reviews = [e for e in S.read_events(limit=RV.REVIEW_LEDGER_SCAN)
                   if e.get("event") == "review"]
        prior = [e for e in reviews if e.get("round_id") == self.round_id]
        # What the GRADER is shown is the item's history, not the round's: a
        # re-offered round's first review otherwise judges `same_as_prior`
        # blind to the refusal that sent the item back. Attempts are still
        # counted on `prior` alone.
        # Since the item's last re-triage, though: that wrote a new contract,
        # and its clause 2 is not the clause 2 an earlier review refused.
        try:
            since = _B.retriage_marks(S.LEDGER_PATH).get(int(self.item_id), float("-inf"))
        except Exception:  # noqa: BLE001 — history is context, not the verdict
            since = float("-inf")
        item_history = [e for e in reviews if e.get("ok")
                        and str(e.get("item_id") or "") == str(self.item_id)
                        and float(e.get("ts") or 0) > since][-3:]
        refused_by_head: dict[str, dict] = {}
        graded_refusals: list[dict] = []
        graded_total = 0
        spent = 0
        # Voided grades by head (#3619): a `review` row carrying a non-empty
        # `unreliable` list is a grading turn that graded nothing. It spends no attempt
        # — nothing on this diff was judged — but it is a TURN, and it used to charge
        # nothing at all: `refused_by_head` is only ever filled from an `ok` row, so the
        # same-head ledger answer below was unreachable for these, and SM_20261030_035050
        # bought two of them over one unchanged head for 687.9 s while every surviving
        # bound read zero. Counted here against REVIEW_HARD_CAP, and per head against
        # REVIEW_VOIDS_PER_HEAD.
        voided_by_head: dict[str, list[dict]] = {}
        for e in prior:
            if not e.get("ok"):
                # Keyed on `unreliable` being PRESENT, never on `ok` being false. The
                # grader-unreachable, unusable-object and unreadable-clause-entries rows
                # are the same `ok: false, blocking: false` shape and carry no
                # `unreliable` key: an engine outage is not a reason to exhaust a round,
                # so it is charged neither this ceiling nor the per-head count.
                if e.get("unreliable"):
                    graded_total += 1
                    voided_by_head.setdefault(str(e.get("head") or ""), []).append(e)
                elif RV.row_is_grader_timeout(e):
                    # 2026-12-24: a timeout no late read recovered graded nothing
                    # either, and it is a TURN too (600 s + the late wait). It
                    # shares the per-head ceiling with the voids, and stays out
                    # of REVIEW_HARD_CAP: an engine that is slow is not a reason
                    # to exhaust a round across heads.
                    voided_by_head.setdefault(str(e.get("head") or ""), []).append(e)
                continue
            graded_total += 1
            if not e.get("blocking"):
                continue
            graded_refusals.append(e)
            h = str(e.get("head") or "")
            if h and h in refused_by_head:
                continue
            if h:
                refused_by_head[h] = e
            # A refusal of the CONTRACT spends nothing: the diff could not
            # have passed a clause no diff can satisfy, and the author's next
            # move — amend, gate again — must not be the one the cap refuses.
            if any(c.get("verdict") == "unsatisfiable" for c in (e.get("clauses") or [])):
                continue
            spent += 1
        attempt = spent + 1
        # The three rows answered from the ledger quote a recorded refusal, so
        # they quote its verdicts with its findings (#2448). The `review` events
        # they replay already carry `clauses` (appended above); dropping them here
        # left a round whose `gate.json` was the only artifact it was told to read
        # holding no clause verdict at all — 12 of the 157 refused rows in the 30
        # days to 2026-10-09 were these, and 0 of the 157 carried `clauses`.
        if graded_total >= RV.REVIEW_HARD_CAP:
            last = graded_refusals[-1] if graded_refusals else {}
            return False, (f"review has graded this round {graded_total} times (ceiling "
                           f"{RV.REVIEW_HARD_CAP}); abort and report — the item comes back "
                           f"to the next round with the findings"), {
                               "review_retry": True, "review_exhausted": True,
                               "review_attempt": spent + 1,
                               "clauses": last.get("clauses") or [],
                               "review_findings": str(last.get("findings") or "")[:1500]}
        # A pending amendment changes the contract, so the SAME head is a
        # different question and has to be graded again. 866-c amended a
        # clause, re-gated the same commit, and was answered from the ledger
        # — the amendment was never looked at, and the round aborted on a
        # refusal of the text it had just replaced. THIS round's amendments
        # only (filtered above): #860's third attempt was bought by one from
        # a round two days gone.
        pending_amendments = list(contract.get("amendments") or [])
        # A clean rebase produces a new commit with an identical diff. The
        # promoter chases a moved base by re-gating, and `_regate_after_move`
        # used to record `review: skipped` for exactly this case — so a
        # landing could be judged on a review of a commit that no longer
        # existed. `git patch-id --stable` is the identity of the CHANGE
        # rather than of the commit, so a prior PASS of the same patch is the
        # same answer to the same question.
        patch_id = self._patch_id()
        if patch_id and not pending_amendments:
            for e in reversed(prior):
                if (e.get("ok") and not e.get("blocking")
                        and str(e.get("patch_id") or "") == patch_id):
                    return True, (f"review: identical diff already passed at "
                                  f"{str(e.get('head') or '')[:8]} (patch-id "
                                  f"{patch_id[:8]}); rebased, not re-graded"), {
                                      "review_reused": True, "patch_id": patch_id,
                                      "review_attempt": attempt,
                                      "clauses": e.get("clauses") or []}

        same = refused_by_head.get(head) if (head and not pending_amendments) else None
        if same is not None:
            findings = str(same.get("findings") or "")[:1500]
            return False, (f"review already refused this exact commit {head[:8]} (attempt "
                           f"{same.get('attempt')}) and nothing has been committed since — "
                           f"no grading turn spent; fix what it names, commit, and gate "
                           f"again: {findings}"), {
                               "review_retry": True, "review_findings": findings,
                               "review_attempt": int(same.get("attempt") or spent),
                               "clauses": same.get("clauses") or [],
                               "review_same_head": True}
        # The third void over one unchanged head, refused in code (#3619). The shape
        # SM_20261030_035050 died in: two `review_unreliable` rows on head 961f2465
        # (190.2 s and 497.7 s), each attempt-spared, none of them visible to the hard
        # cap, the per-round cap or the same-head answer above — the round stopped
        # because an AGENT decided to, and its `round_aborted` reason is prose. This one
        # is not an `external_blocker` on purpose: `automod_gate_wait` turns that key
        # into "wait and gate again, do NOT abort" and publishes its own `retry_after_s`,
        # which is the opposite instruction. The detail carries the mis-bound pair —
        # the file the line count was bounded against with that count — which #3579
        # already puts in `citation_unresolved`, pulled with its own predicate rather
        # than rebuilt here.
        voids = ([] if pending_amendments or not head
                 else list(voided_by_head.get(head) or []))
        if len(voids) >= RV.REVIEW_VOIDS_PER_HEAD:
            last = voids[-1]
            pair = ""
            for cand in ([u for c in (last.get("clauses") or [])
                          for u in (c.get("citation_unresolved") or [])]
                         + list(last.get("unreliable") or [])):
                if "long enough to hold it" in str(cand):
                    pair = str(cand)
                    break
            timed_out = sum(1 for v in voids if RV.row_is_grader_timeout(v))
            if timed_out == len(voids):
                why = (f"review has timed out {len(voids)} times on this exact commit "
                       f"{head[:8]} (ceiling {RV.REVIEW_VOIDS_PER_HEAD} per head) with no "
                       f"verdict even after the late read, and nothing has been committed "
                       f"since — no grading turn spent: the grader cannot finish this diff "
                       f"inside its clock")
                tail = (" — abort and report (automod_abort with this as the reason); a "
                        "third grade of an unchanged head runs into the same clock, and the "
                        "item comes back to the next round with it")
            else:
                why = (f"review has voided {len(voids)} grades on this exact commit "
                       f"{head[:8]} (ceiling {RV.REVIEW_VOIDS_PER_HEAD} per head"
                       + (f", {timed_out} of them grader timeouts" if timed_out else "")
                       + ") and nothing "
                       f"has been committed since — no grading turn spent: the grader keeps "
                       f"re-asking with a citation that is not in the tree it is handed")
                tail = (" — abort and report (automod_abort with this as the reason); a "
                        "third grade of an unchanged head answers the same question with the "
                        "same phantom citation, and the item comes back to the next round "
                        "with it")
            why += f": {pair}" if pair else ""
            return False, (why + tail), {
                    "review_retry": True, "review_exhausted": True,
                    "review_voids_on_head": len(voids),
                    **({"review_timeouts_on_head": timed_out} if timed_out else {}),
                    "review_unreliable": last.get("unreliable") or [],
                    "review_attempt": attempt,
                    "clauses": last.get("clauses") or []}
        # Same reason: a round holding an unratified amendment has not had
        # its new contract judged even once. The HARD_CAP above still bounds
        # it — that one counts grading turns, not refusals, so amendments
        # cannot buy unlimited passes.
        if attempt > RV.REVIEW_MAX_PER_ROUND and not pending_amendments:
            last = graded_refusals[-1] if graded_refusals else {}
            return False, (f"review already sent this round back {RV.REVIEW_MAX_PER_ROUND} "
                           f"times; abort and report (automod_abort with the findings as "
                           f"the reason) — the item comes back to the next round with them"), {
                               "review_retry": True, "review_exhausted": True,
                               "review_attempt": attempt,
                               "clauses": last.get("clauses") or [],
                               "review_findings": str(last.get("findings") or "")[:1500]}
        changed = list(self.report.changed_paths)
        changed_tests = TP.pick_test_files(changed, self.worktree)
        # The checker behind these findings is the LIVE module: `RV` was imported
        # by a gate process running from `~/lloyd`, because a round worktree has no
        # `.venvs/` to run under, so only the file ARGUMENTS point at the round.
        # When the round's own diff edits `review.py`, the code deciding whether its
        # tests can fail is the version the round replaces, and that version has no
        # standing to refuse it — the wrapper demotes its blocking findings to
        # advisory and hands back the sentence that says why (#1755; SM_20260928_
        # 210355 spent its second and last review attempt on four of its own
        # fixture strings).
        pre, honesty_note = RV.honesty_prechecks_with_standing(
            self.worktree, self.base, changed, n_clauses=len(contract["clauses"]))
        return {"contract": contract, "head": head, "attempt": attempt,
                "patch_id": patch_id, "pending_amendments": pending_amendments,
                "item_history": item_history, "changed": changed,
                "changed_tests": changed_tests, "pre": pre,
                "honesty_note": honesty_note}

    @staticmethod
    def _review_key(ctx: dict) -> dict:
        """What a prefetched grade must still agree with to be joined."""
        return {"head": ctx["head"], "patch_id": ctx["patch_id"], "attempt": ctx["attempt"],
                "clauses": list(ctx["contract"]["clauses"]),
                "amendments": [(a.get("clause"), a.get("now"))
                               for a in ctx["pending_amendments"]]}

    def _review_call(self, ctx: dict, snapshot: Path | None, snap_note: str, started: float, *,
                     test_counts: dict, pre_existing_failures: list[str],
                     scratch_dir: Path | None = None, on_session=None) -> dict:
        """The grading turn itself, and the `review` event it will be recorded
        under. Leaves `snapshot` for the caller to drop."""
        from scripts.automod import review as RV
        head, pending_amendments = ctx["head"], ctx["pending_amendments"]
        grade_root = snapshot or self.worktree
        # `grader_model` is the slot; `grader_model_served` is whatever was sitting in
        # it while this grade ran (#3753). A slot name re-points under a verdict when
        # the engine behind it is upgraded, the served string cannot, so a movement in
        # the refusal rate is attributable to the diff or to the instrument by reading
        # the two fields side by side.
        base_event = {"event": "review", "round_id": self.round_id, "item_id": self.item_id,
                      "attempt": ctx["attempt"], "head": head,
                      "grader_model": GRADER_MODEL_ALIAS,
                      "grader_model_served": grader_served_model(GRADER_MODEL_ALIAS),
                      "snapshot": bool(snapshot), "snapshot_note": snap_note,
                      "prechecks": ctx["pre"],
                      # Why a `blocking` honesty finding may not appear here: the
                      # sentence names the module the round edits and the findings
                      # it demoted. Recorded, not merely applied, so the next
                      # reader of a passing review can tell "no dishonest tests"
                      # from "the checker had no standing to call them that".
                      "honesty_note": ctx.get("honesty_note") or "",
                      "validated_head": head, "validated_worktree": str(grade_root),
                      # A refusal shown an amendment is a judgment of a new
                      # contract; `backlog.review_disagreement` reads this so
                      # it does not count the amended pass as a repeat.
                      "patch_id": ctx["patch_id"],
                      "amendments_shown": [a.get("clause") for a in pending_amendments]}
        kwargs = dict(round_id=self.round_id, worktree=grade_root, base=self.base,
                      contract=ctx["contract"], changed_paths=ctx["changed"],
                      test_counts=test_counts,
                      python=self.python, child_env=self._child_env(grade_root),
                      scratch_dir=scratch_dir or (W.round_dir(self.round_id) / "gate-state"),
                      # The item's recent reviews across rounds, so the
                      # grader judges repeats itself (`same_as_prior`)
                      # rather than the ledger inferring them by head.
                      prior_reviews=ctx["item_history"],
                      pre_existing_failures=pre_existing_failures)
        shown = list(pre_existing_failures or [])
        res = self._recall_verdict(ctx, shown)
        if res is not None:
            # A verdict this round already paid for and never delivered (finding 3).
            base_event["review_verdict_reused"] = res.pop("verdict_reused", {})
            # The engine that GRADED it, not the one serving now (finding 8).
            if base_event["review_verdict_reused"].get("grader_model_served"):
                base_event["grader_model_served"] = \
                    base_event["review_verdict_reused"]["grader_model_served"]
        else:
            if on_session is not None:
                # A prefetch: its timed-out turn is not cancelled in the thread,
                # because the rung joins it later and reads its session again.
                kwargs["cancel_on_timeout"] = False

                def _on_session(sid, _cb=on_session):
                    # Booked the moment the session exists: a gate that stops at
                    # `tests` exits and kills this thread, and the grader's verdict
                    # still lands in its session file for the next gate to read.
                    self._remember_verdict(ctx, {"session_id": sid, "head": head,
                                                 "pre_existing_shown": shown,
                                                 "grader_model_served":
                                                     base_event["grader_model_served"]})
                    _cb(sid)
                kwargs["on_session"] = _on_session
            res = RV.grade(**kwargs)
            if res.get("session_id"):
                self._remember_verdict(ctx, {
                    "session_id": res.get("session_id"), "head": head,
                    "sessions_dir": str(res.get("sessions_dir") or ""),
                    "structured": res.get("structured") if res.get("ok") else None,
                    "pre_existing_shown": shown,
                    "grader_model_served": base_event["grader_model_served"]})
        base_event.update({"session_id": res.get("session_id"),
                           "seconds": round(time.time() - started, 1),
                           # Waits the grader sat out because another
                           # round was landing. On the scorecard, so a
                           # grader that is chronically unavailable is a
                           # number rather than a story.
                           "retries": int(res.get("retries") or 0),
                           "waited_s": float(res.get("waited_s") or 0.0)})
        return {"res": res, "snapshot": snapshot, "started": started,
                "grade_root": grade_root, "base_event": base_event}

    # ── the review graded beside the tests rung ───────────────────────
    # The grader needs nothing the tests rung computes before it can start:
    # the suite's counts only colour one prompt line, and the two things that
    # decide a verdict — a green rung, and which failures predate the round —
    # are applied in Python by `parse_review` AFTER the grader answers. So
    # the grading turn (p50 ~280 s) starts when the suite (p50 ~150 s) does,
    # and is joined to the real tests result when the review rung is reached.
    # `automod.gate.concurrent_review: false` is the serial ladder exactly.

    def _review_hold_answer(self):
        """The review rung's refusal, given BEFORE the tests rung, when a person
        holds the pool and this round owes a grade; None otherwise.

        Finding 4 (2026-12-24): the hold was read only at dispatch, after the tests
        rung, so 4 rounds re-gated 3-6 times each within minutes, each spending a
        tests run on a grade that could not happen, and all 4 were abandoned with
        green tests. Asked only when a grade is owed — no item, or a rung that would
        answer from the ledger, is not held — and answered as the rung's own
        external block (`blocker_kind: operator_hold`, a `retry_after_s` sized for a
        hold rather than an engine blip). `automod.review.hold_precheck: false`
        turns it off; the dispatch-time refusal in `run_grader` stays either way.
        """
        from scripts.automod import review as RV
        if not self.item_id or not RV.hold_precheck_on():
            return None
        holder = RV.operator_hold_armed()
        if not holder:
            return None
        try:
            ctx = self._review_prepare()
        except Exception as exc:  # noqa: BLE001 — the rung will ask again
            print(f"[warn] review hold precheck could not prepare: {exc}")
            return None
        if isinstance(ctx, tuple):
            return None
        kind = RV.BLOCKER_OPERATOR_HOLD
        return False, (f"review cannot run: {RV.OPERATOR_HOLD_ERROR} (holder {holder}); checked "
                       f"before the tests rung, which was not run — a person has the machine, "
                       f"not the diff; neither the item's attempt nor a review attempt is "
                       f"spent. Gate again once the hold is released"), {
                           "external_blocker": True, "external_failures": [],
                           "external_reason": RV.REVIEW_EXTERNAL_REASONS[kind],
                           "blocker_kind": kind, "retry_after_s": RV.review_retry_after_s(kind),
                           "operator_hold": holder, "review_hold_precheck": True}

    def _start_review_prefetch(self) -> None:
        """Start the review's grading turn in a daemon thread, if owed."""
        self._review_prefetch = None
        if not self.item_id or not _gate_cfg("concurrent_review", True):
            return
        try:
            ctx = self._review_prepare()
        except Exception as exc:  # noqa: BLE001 — the rung will ask again, serially
            print(f"[warn] review prefetch not started: {type(exc).__name__}: {exc}")
            return
        if isinstance(ctx, tuple):
            return  # the rung answers without a grade; nothing to start
        pf = _ReviewPrefetch(self._review_key(ctx))
        head = ctx["head"]

        def _body():
            try:
                started = time.time()
                # Its own checkout and its own scratch dir: a discarded
                # prefetch whose grader is still running must not share a
                # tree or a `run_tests.sh` with the serial grade that
                # replaces it.
                snap, note = self._review_snapshot(head, suffix="-prefetch")
                if not pf.adopt_snapshot(snap):
                    self._drop_snapshot(snap)
                    return
                pf.bundle = self._review_call(
                    ctx, snap, note, started, test_counts={}, pre_existing_failures=[],
                    scratch_dir=W.round_dir(self.round_id) / "gate-state" / "review-prefetch",
                    on_session=pf.set_session)
            except BaseException as exc:  # noqa: BLE001 — reported at the join
                pf.error = exc
            finally:
                pf.done.set()

        # Daemon, never an executor: `concurrent.futures` workers are joined
        # at interpreter exit, and a gate that stopped at `tests` must not sit
        # out a five-minute grading turn before its process can end.
        t = threading.Thread(target=_body, name=f"review-prefetch-{self.round_id}", daemon=True)
        pf.thread = t
        self._review_prefetch = pf
        t.start()
        print(f"[info] review grading started beside the tests rung ({head[:8]})")

    def _take_review_prefetch(self, ctx: dict, pre_existing_failures: list[str]):
        """`(bundle, concurrent, discard_reason)` for the rung to judge.

        `bundle` is None when there is no usable prefetch and the rung must
        grade serially; `discard_reason` then says why one was thrown away.
        """
        pf = getattr(self, "_review_prefetch", None)
        self._review_prefetch = None
        if pf is None:
            return None, False, ""
        join_red = bool(_gate_cfg("concurrent_review_join_red", True))
        if pre_existing_failures and not join_red:
            # The grader was not told which failures predate the round, and
            # the prompt is where it is told — so grade again, as before.
            why = (f"the tests rung passed over {len(pre_existing_failures)} pre-existing "
                   f"failure(s) the prefetched grader was not told about")
        else:
            now = self._review_key(ctx)
            moved = [k for k in now if now[k] != pf.key.get(k)]
            why = f"{', '.join(moved)} changed since it started" if moved else ""
        if not why:
            # No timeout beyond the grade's own: `RV.grade` is bounded, and a
            # serial grade would wait exactly as long.
            pf.done.wait()
            if pf.error is not None:
                why = f"it raised {type(pf.error).__name__}: {str(pf.error)[:200]}"
            elif pf.bundle is None:
                why = "it produced nothing"
            else:
                why = self._prefetch_failure(pf.bundle)
                if not why and pre_existing_failures:
                    # Finding 3 (2026-12-24): the prefetch used to be thrown away
                    # whenever the tests rung carried ANY pre-existing failure — 53
                    # grades a week, re-graded serially — and 0 of 40 serial
                    # re-grades had a clause resting on a pre-existing node.
                    # `parse_review` vetoes such a `met` either way; what the
                    # serial grade adds is a grader that was TOLD, so it is
                    # bought only when the prefetched verdict cites one.
                    from scripts.automod import review as RV
                    cited = RV.cited_pre_existing(pf.bundle["res"].get("structured"),
                                                  pre_existing_failures,
                                                  worktree=pf.bundle.get("grade_root"),
                                                  changed=ctx.get("changed_tests") or ())
                    if cited:
                        why = (f"it cites {len(cited)} node(s) the tests rung passed over as "
                               f"pre-existing, which the prefetched grader was not told "
                               f"about: {', '.join(cited[:3])}")
                        self._stash_discarded_verdict(pf.bundle)
                if not why:
                    return pf.bundle, True, ""
        self._abandon_prefetch(pf)
        print(f"[info] review prefetch discarded: {why}")
        return None, False, why

    # ── verdicts paid for and never read (finding 3, 2026-12-24) ──────
    # 111 of 239 round-grader sessions in the week to 2026-12-23 appear on no
    # review row, and 104 of them ran to a full verdict: gates that stopped at
    # `tests`, discarded prefetches, client timeouts. Each grade is booked in
    # the round's `gate-state/review-verdicts.json` under (patch-id, clauses,
    # amendments) — its session the moment it exists, its verdict when it
    # arrives — and a later grade of the same question in this round reads it
    # instead of buying another turn. Only a verdict no review row ever carried
    # is reused: a delivered refusal is already answered by the ledger, and
    # re-delivering it on a rebased head would charge the same diff twice.
    # `automod.review.verdict_cache: false` turns it off.
    _verdict_lock = threading.Lock()

    def _verdict_store(self) -> Path | None:
        """The round's verdict file, or None when the round dir does not exist
        (a test's synthetic round: nothing is written outside a real round)."""
        root = W.round_dir(self.round_id)
        if not root.is_dir():
            return None
        return root / "gate-state" / "review-verdicts.json"

    @staticmethod
    def _verdict_key(ctx: dict) -> str:
        import hashlib  # noqa: PLC0415 — local, as elsewhere in this module
        blob = json.dumps([str(ctx.get("patch_id") or ""), list(ctx["contract"]["clauses"]),
                           [[a.get("clause"), a.get("now")] for a in ctx["pending_amendments"]]],
                          sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]

    def _read_verdicts(self, path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _remember_verdict(self, ctx: dict, entry: dict) -> None:
        """Book one grade under its question. Never raises: a lost row costs reuse."""
        from scripts.automod import review as RV
        if not ctx.get("patch_id") or not RV.verdict_cache_on():
            return
        try:
            path = self._verdict_store()
            if path is None:
                return
            key = self._verdict_key(ctx)
            with self._verdict_lock:
                data = self._read_verdicts(path)
                old = data.get(key) if isinstance(data.get(key), dict) else {}
                if old.get("session_id") and old.get("session_id") != entry.get("session_id") \
                        and isinstance(old.get("structured"), dict) \
                        and not isinstance(entry.get("structured"), dict):
                    return  # never trade a held verdict for a pending one
                merged = {**old, **{k: v for k, v in entry.items() if v not in (None, "")},
                          "ts": time.time()}
                if entry.get("session_id") != old.get("session_id"):
                    merged["structured"] = entry.get("structured")
                data[key] = merged
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
                tmp.replace(path)
        except Exception as exc:  # noqa: BLE001 — bookkeeping, never the verdict
            print(f"[warn] review verdict not booked: {type(exc).__name__}: {exc}")

    def _recall_verdict(self, ctx: dict, pre_existing_failures: list[str]) -> dict | None:
        """A `run_grader`-shaped answer for this question from a grade this round
        already paid for, or None. Never raises."""
        from scripts.automod import review as RV
        if not ctx.get("patch_id") or not RV.verdict_cache_on():
            return None
        try:
            path = self._verdict_store()
            if path is None or not path.exists():
                return None
            entry = self._read_verdicts(path).get(self._verdict_key(ctx))
            if not isinstance(entry, dict) or not entry.get("session_id"):
                return None
            sid = str(entry["session_id"])
            structured = entry.get("structured")
            via = "booked"
            if not isinstance(structured, dict):
                sessions_dir = entry.get("sessions_dir") or ""
                if not sessions_dir:
                    from app.paths import production_data_root
                    sessions_dir = str(production_data_root() / "sessions")
                found = RV.session_verdict(sessions_dir, sid)
                structured = (found or {}).get("structured")
                via = "session"
            if not isinstance(structured, dict):
                return None
            if any(e.get("event") == "review" and e.get("ok")
                   and str(e.get("session_id") or "") == sid
                   for e in S.read_events(limit=RV.REVIEW_LEDGER_SCAN)):
                return None
            unshown = set(pre_existing_failures or []) - set(entry.get("pre_existing_shown") or [])
            # The prefetch's own rule, so the cache cannot undo its switch: a grader
            # not told of a pre-existing failure answers only when its verdict cites
            # none of them, and with `concurrent_review_join_red` off, not at all.
            if unshown and (not _gate_cfg("concurrent_review_join_red", True)
                            or RV.cited_pre_existing(structured, unshown)):
                return None
            print(f"[info] review verdict reused from session {sid} ({via})")
            return {"ok": True, "error": "", "session_id": sid, "structured": structured,
                    "structured_error": "", "text": "", "stop_reason": None,
                    "duration_s": 0.0, "retries": 0, "waited_s": 0.0,
                    "verdict_reused": {"session_id": sid, "via": via,
                                       "graded_head": str(entry.get("head") or ""),
                                       "graded_at": entry.get("ts"),
                                       "grader_model_served":
                                           str(entry.get("grader_model_served") or "")}}
        except Exception as exc:  # noqa: BLE001 — a cache that fails is a fresh grade
            print(f"[warn] review verdict cache unreadable: {type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def _prefetch_failure(bundle: dict) -> str:
        """Why a finished prefetch is not the rung's answer, or "" when it is.

        A prefetch whose grade FAILED used to be joined as the answer (finding 2,
        2026-12-24): `_take_review_prefetch` returned any bundle without reading
        `res["ok"]`, and 12 rows of the week before had that failure in hand long
        before the rung arrived (`rung_wait_s: 0.0`). A failure is no prefetch.
        A timed-out one gets one more read of its session first — the grader
        kept going after the client hung up (finding 1), and the tests rung has
        been running all that while — then the rung grades serially.
        """
        from scripts.automod import review as RV
        res = bundle.get("res") or {}
        if res.get("ok"):
            return ""
        if RV.review_blocker_kind(res) == RV.BLOCKER_GRADER_TIMEOUT and res.get("session_id"):
            RV.await_late_verdict(res, budget_s=RV.late_verdict_wait_s())
            if res.get("ok"):
                return ""
            # The serial grade replaces it, and its checkout goes with the abandon.
            try:
                RV.cancel_grader(str(res["session_id"]))
            except Exception:  # noqa: BLE001 — best effort
                pass
        return f"its grade failed ({str(res.get('error') or 'no structured review')[:200]})"

    #: A finished prefetch verdict thrown away for a reason that leaves the QUESTION
    #: unchanged (it cited a pre-existing node), kept so the serial re-grade of the
    #: same head can be compared with it (finding 9). None otherwise.
    _discarded_verdict: dict | None = None

    def _stash_discarded_verdict(self, bundle: dict) -> None:
        res = (bundle or {}).get("res") or {}
        if res.get("ok") and isinstance(res.get("structured"), dict):
            self._discarded_verdict = {"session_id": str(res.get("session_id") or ""),
                                       "structured": res["structured"]}

    def _discard_review_prefetch(self, why: str) -> None:
        """Throw a prefetch away without recording anything.

        The gate stopped before the review rung (a red `tests` or
        `prompt_surface`, or an exception), or the rung answered without a
        grade: no `review` event is written and no attempt is spent, because
        nothing was judged. The grader's backend turn is cancelled best
        effort; one that was not yet streaming may run to its own end on the
        live backend and its answer goes nowhere. That is accepted — it costs
        the primary one grading turn, never a verdict.
        """
        pf = getattr(self, "_review_prefetch", None)
        self._review_prefetch = None
        if pf is None:
            return
        self._abandon_prefetch(pf)
        print(f"[info] review prefetch discarded: {why}")

    def _abandon_prefetch(self, pf: "_ReviewPrefetch") -> None:
        snap, session_id = pf.abandon()
        self._drop_snapshot(snap)
        if session_id and not pf.done.is_set():
            self._cancel_grader(session_id)

    @staticmethod
    def _cancel_grader(session_id: str) -> None:
        try:
            from scripts.automod import review as RV
            RV.cancel_grader(session_id)
        except Exception as exc:  # noqa: BLE001 — best effort
            print(f"[warn] could not cancel the prefetched grader {session_id}: {exc}")

    def _patch_id(self) -> str:
        """`git patch-id --stable` of this round's whole diff, or "".

        The identity of the CHANGE rather than of the commit: a clean rebase
        moves the head and leaves this alone. Never raises — an unavailable
        patch-id costs the reuse, not the rung.
        """
        try:
            # The tested head, like `_review_prepare` (finding 12), not whatever
            # the live worktree has moved to since.
            diff = _run(["git", "diff", f"{self.base}...{self.report.head or 'HEAD'}"],
                        cwd=self.worktree, timeout=120).stdout
            if not diff.strip():
                return ""
            proc = subprocess.run(["git", "patch-id", "--stable"],
                                  input=diff, capture_output=True, text=True,
                                  timeout=60, check=False)
            return (proc.stdout.split() or [""])[0]
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] could not compute a patch-id: {exc}")
            return ""

    def _review_snapshot(self, head: str, suffix: str = "") -> tuple[Path | None, str]:
        """A detached checkout of `head` for the grader to read and test.

        The worktree is the author's, and on 2026-09-11 the author kept
        editing while a review ran — the grader caught a test file mid-write.
        A checkout of the commit cannot move. Lives under the round's scratch
        dir, registered against the live repo like the tests rung's baseline
        probe, and removed in `_drop_snapshot`. Falls back to the working
        tree with a note when git will not cooperate; the note rides the
        event so a graded working tree is visible, not silent.
        """
        if not head:
            return None, "no head to snapshot; graded the working tree"
        wt = W.round_dir(self.round_id) / "gate-state" / f"review-{head[:12]}{suffix}"
        shutil.rmtree(wt, ignore_errors=True)
        r = W.git(self.live, "worktree", "add", "--detach", "-q", str(wt), head)
        if r.returncode != 0 or not wt.exists():
            return None, (f"snapshot failed ({(r.stderr or '').strip()[:160]}); "
                          f"graded the working tree")
        return wt, f"graded a detached checkout of {head[:8]}"

    def _drop_snapshot(self, wt: Path | None) -> None:
        if not wt:
            return
        try:
            W.git(self.live, "worktree", "remove", "--force", str(wt))
        except Exception:
            pass
        shutil.rmtree(wt, ignore_errors=True)
        try:
            W.git(self.live, "worktree", "prune")
        except Exception:
            pass

    def _settle_amendments(self, amendments: list[dict], parsed: dict, kind: str) -> None:
        """Ratify or refuse the clause amendments this review was shown.

        The author may amend only a clause the previous review called
        unsatisfiable, and the amendment holds only if the next review
        accepts it — the second reader's judgment, not the author's. A
        refusal restores the clause. Best effort: a backlog write that fails
        costs the bookkeeping, never the verdict.
        """
        if not amendments or not self.item_id:
            return
        from scripts.automod import backlog as B
        ok = bool(parsed.get("amendments_ok", True))
        note = str(parsed.get("amendments_note") or "")[:600]
        if parsed.get("amendments_answered") is False:
            # The grader was shown the amendment and said nothing about it (finding
            # 12, 2026-12-24): silence used to ratify. Now it ratifies only a review
            # that passed — every clause, amended text included, graded met — and a
            # refusal that never answered restores the clause for the next review.
            ok = kind == "pass"
            note = (note + " " if note else "") + (
                "(the grader gave no amendments_ok answer; "
                + ("ratified because the review passed)" if ok else
                   "not ratified because the review did not pass)"))
        try:
            B.settle_amendments(self.item_id, self.round_id, ratified=ok, note=note)
        except Exception as exc:  # pragma: no cover - bookkeeping only
            print(f"[warn] settle_amendments failed: {exc}")

    def rung_venv(self):
        if not spec.touches_requirements(self.report.changed_paths):
            return True, "requirements unchanged — using the live venv", {
                "skipped": True, "reason": "requirements unchanged"}
        if not UV_BIN.exists():
            return False, f"uv not found at {UV_BIN}", {}

        live_venv = self.live / ".venvs" / "lloyd"
        clone = self.worktree / ".venvs" / "lloyd"
        clone.parent.mkdir(parents=True, exist_ok=True)
        # /home is btrfs, so this is a copy-on-write clone: measured at 3.2s
        # and effectively zero allocation for the 6.2GB / 48k-file venv, and
        # writes to the clone do not touch the live one.
        #
        # `--reflink=always` deliberately, not `auto`: auto falls back to a
        # real 6GB copy *silently*, so a filesystem change would turn this rung
        # into a multi-minute mystery. Fail loudly, then retry as a real copy
        # so the gate still works — but say which happened.
        cp = _run(["cp", "--reflink=always", "-a", str(live_venv), str(clone)], timeout=900)
        reflinked = cp.returncode == 0
        if not reflinked:
            shutil.rmtree(clone, ignore_errors=True)
            cp = _run(["cp", "-a", str(live_venv), str(clone)], timeout=1800)
            if cp.returncode != 0:
                return False, f"venv clone failed: {cp.stderr[-400:]}", {}

        lock = self.worktree / "requirements.lock"
        req = lock if lock.exists() else self.worktree / "requirements.txt"
        inst = _run([str(UV_BIN), "pip", "install", "-r", str(req),
                     "--python", str(clone / "bin" / "python")], timeout=1800)
        if inst.returncode != 0:
            return False, f"uv pip install failed: {(inst.stdout + inst.stderr)[-800:]}", {}

        imp = _run([str(clone / "bin" / "python"), "-c", "import server, agent_mcp.main"],
                   cwd=self.worktree, env=self._child_env(), timeout=300)
        if imp.returncode != 0:
            return False, f"candidate venv cannot import the app: {(imp.stdout + imp.stderr)[-600:]}", {}

        self.python = clone / "bin" / "python"
        self.report.venv = str(clone)
        how = "reflink clone" if reflinked else "FULL COPY (reflink unavailable)"
        return True, f"candidate venv built ({how} + delta) and imports cleanly", {
            "reflinked": reflinked}

    def rung_canary_boot(self):
        self._canary = C.Canary(W.round_dir(self.round_id), self.worktree,
                                python=self.python)
        self._canary.start()
        rep = self._canary.probe(timeout=180)
        if not rep["ok"]:
            return False, "; ".join(rep["errors"])[:900], {"probe": rep.get("internal_tools")}
        ok, why = self._canary.assert_commit(self.report.head)
        if not ok:
            return False, why, {}
        return True, f"booted; {rep.get('internal_tools')} internal tools; commit verified", {
            "internal_tools": rep.get("internal_tools")}

    def rung_canary_smoke(self):
        if self.skip_smoke:
            # Passes, because "no engine here" is not a defect in the candidate
            # — but it is recorded as a skip so the promotion record shows the
            # check did not happen, and `promoted` events can be filtered on it.
            return True, f"SKIPPED (engine unreachable: {self._smoke_skip_reason})", {
                "skipped": True, "reason": self._smoke_skip_reason,
                "has_trace": False, "no_trace_reason": "skipped"}
        if self._canary is None:
            # `_canary` is built by `rung_canary_boot` inside THIS process, so this
            # rung can only run against a real canary when the boot ran here too.
            # `_reuse_rule` now refuses a reused boot with no `canary_smoke` entry
            # (#4347), and this is the residual: a named failed rung where the bare
            # deref below raised `AttributeError: 'NoneType' object has no attribute
            # 'smoke'` and the ledger showed an engine fault at 0.0s — 5 rows over 4
            # rounds, newest SM_20261117_132548, where a real smoke failure left no
            # entry while the green boot stayed reusable.
            return False, ("canary_smoke cannot run: the canary object is unset, so "
                           "canary_boot did not run in this process"), {
                "has_trace": False,
                "no_trace_reason": "canary object unset — canary_boot did not run"}
        rep = self._canary.smoke(timeout=240)
        # The turn's structural trace rides in the rung data whether or not
        # the four assertions held (#828). It is observation only: nothing
        # below may turn a trace difference into a failure.
        trace = CS.trace_of(rep)
        if not rep["ok"]:
            return False, "; ".join(rep["errors"])[:900], {
                **{k: rep.get(k) for k in ("tool_called", "tool_result_ok", "done")},
                **trace, "has_trace": True}
        diff, baseline = self._canary_trace_diff(trace, rep)
        against = (f"vs {baseline.get('round_id') or '?'}" if diff["has_baseline"]
                   else "no previous trace")
        return True, (f"real turn in {rep['duration_s']}s; Bash dispatched, "
                      f"sentinel round-tripped; trace {against}: "
                      f"{CS.format_comparison(diff)}"), {
            "duration_s": rep["duration_s"],
            "sentinel_in_response": rep.get("sentinel_in_response"),
            **trace, "has_trace": True, "trace_diff": diff,
            "trace_baseline": {k: baseline.get(k) for k in
                               ("round_id", "head", "recorded_at")} if baseline else None}

    def _canary_trace_diff(self, trace: dict, rep: dict) -> tuple[dict, dict | None]:
        """Compare against the previous passing smoke's trace, then store this one.

        The baseline lives in its own state file (`S.canary_trace_path()`),
        never in `last_known_good.json` — the guardian is that file's only
        writer. Wholly guarded: a trace that cannot be read or written costs
        the comparison, never the rung."""
        previous = None
        try:
            previous = S.read_canary_trace()
        except Exception as exc:  # noqa: BLE001 — observation is not the gate
            print(f"[warn] could not read the canary trace baseline: {exc}")
        diff = CS.compare_traces(trace, (previous or {}).get("trace"))
        try:
            S.write_canary_trace({
                "round_id": self.round_id, "head": self.report.head,
                "recorded_at": S.now_iso(),
                "trace": {**trace, "duration_s": rep.get("duration_s")}})
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] could not write the canary trace baseline: {exc}")
        return diff, previous

    def _preflight_buckets(self) -> dict[str, list[str]]:
        """Rung 0's bucket split, as it recorded it. The `config_value` bucket
        is content-judged there and nowhere else, so the drill reads it back
        rather than re-deriving it from paths."""
        for r in self.report.rungs:
            if r.name == "preflight" and isinstance(r.data, dict):
                return r.data.get("buckets") or {}
        return {}

    def rung_drill(self):
        buckets = self._preflight_buckets()
        if not spec.requires_drill(self.report.changed_paths, buckets=buckets):
            return True, "no protected paths touched — drill not required", {
                "skipped": True, "reason": "no protected paths"}
        from scripts.automod import rehearse
        # Stop the gate's canary first: the drill needs the ports.
        if self._canary:
            self._canary.stop()
            self._canary = None
        ok, detail = rehearse.run_drill(self.round_id, self.worktree, self.base,
                                        python=self.python)
        return ok, detail, {}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Run the self-modification gate")
    ap.add_argument("--round-id", required=True)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--skip-smoke", action="store_true",
                    help="skip the live-LLM turn (CI without vLLM)")
    args = ap.parse_args(argv)

    g = Gate(args.round_id, Path(args.worktree), args.base, skip_smoke=args.skip_smoke)
    report = g.run()
    out = S.ROUNDS_DIR / args.round_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "gate.json").write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.ok else 1


# ── below every rung on purpose ──────────────────────────────────────────────
# These three live at the end of the module so that adding them shifts no line
# number above: `measurement.md` anchors a sentence into this file by line, and
# `tests/test_architecture_coverage_doc_claims.py` refuses an anchor that stops
# landing inside the definition its own sentence names. Placement is not a style
# choice there — an edit that moves a cited line silently un-anchors a claim about
# a different subsystem. They are module globals, resolved when `_review_call`
# runs, so defining them after `Gate` costs nothing.

# ── who actually graded ──────────────────────────────────────────────────────
#: The model slot the review rung grades with. It is `RV.grade`'s own default and
#: `Gate._review_call` never passes `model=` (verified across every call site on
#: 2026-11-04), so this alias is what every grade on the box runs under —
#: `tests/test_gate_concurrent_review.py::test_the_recorded_alias_is_the_one_grade_defaults_to`
#: pins the two together, because an alias copied here would go stale silently the
#: moment the default moved.
GRADER_MODEL_ALIAS = "primary"

#: What `grader_model_served` holds when the grading endpoint would not name itself.
#: Deliberately NOT the alias: #3753 exists because the alias re-points whenever the
#: primary slot is upgraded, so substituting it for a failed probe would print back
#: the exact claim this field exists to stop. `coverage_leg.measurement_context`
#: refused the same substitution with `"unresolved"`, for the same reason.
GRADER_SERVED_UNKNOWN = "unknown"


def grader_served_model(model_alias: str = GRADER_MODEL_ALIAS) -> str:
    """What the engine serving `model_alias` says it is serving, or `unknown`.

    #3753: the review event recorded `grader_model: "primary"` — a slot name, not an
    identity — while that slot is upgraded in place (#545's triage recorded the
    primary slot swapping to `Qwen3.8-Flash-Next-nvfp4` under commit `4ee58ce`), so a
    movement in the refusal rate could not be told apart from a movement in the
    grader. One `GET /v1/models` answers it, through the resolver this repo already
    has for alias→served — `scripts/autoresearch/coverage_leg.py::resolve_served_model`
    (`app.model_identity.probe_served_model` over `bench_runner._endpoint_for`), which
    already returns `None` rather than a guess. No fourth probe path is opened here.

    The cost is one request to the engine that is about to grade, immediately before
    it grades, and it never raises: an engine that will not name itself is recorded as
    `unknown` and the grade proceeds anyway, because a grader that is merely mute must
    not cost a round its rung (#1549/#3749: record, do not refuse).
    """
    try:
        from scripts.autoresearch.coverage_leg import resolve_served_model
        served = resolve_served_model(model_alias) or ""
    except Exception as exc:  # noqa: BLE001 — the record says `unknown`, it does not lie
        print(f"[warn] grader identity probe failed for {model_alias}: "
              f"{type(exc).__name__}: {exc}")
        served = ""
    return served.strip() or GRADER_SERVED_UNKNOWN



# ── judgment_replay: the rung that measures a round's edit to a judge ────────
# Defined in its own module and attached here, at the foot, for the reason the
# block above gives: a method added inside `Gate` would move every cited line
# below it. `scripts/automod/judgment_replay.py` holds the whole account — what
# fires it (a judging prompt's text, not its file), the two instruments, and why
# a missing baseline or a busy engine is an external blocker and never a pass.
def _rung_judgment_replay(self):
    from scripts.automod import judgment_replay as JR
    return JR.rung(self)


Gate.rung_judgment_replay = _rung_judgment_replay


# ── Affected-test selection, in shadow (2026-11-23) ─────────────────────────
# The `tests` rung still runs the whole suite; afterwards the wrapper records
# what an import-graph selection would have run and which blamed red nodes it
# would have missed. It returns the rung's own result untouched and swallows its
# own errors: a measurement never costs a round its rung.
# `scripts/automod/affected_tests.py` holds the account.
from scripts.automod import affected_tests as _affected_tests  # noqa: E402

_affected_tests.attach(Gate)


if __name__ == "__main__":
    raise SystemExit(main())


# --------------------------------------------------------------------------- #
# #3068: a parallel-only node carries its own recent record. Appended here, at
# the end of the module, so no line a doc or test cites above moves.
# --------------------------------------------------------------------------- #

#: How many of the newest full `tests` rungs a node named "failed only under
#: parallel load" has its history read over — off the rounds store the floors
#: already walk (one `gate.json` per round, newest first by name), within
#: `PYTEST_SKIP_BASE_SCAN_CAP` directories.
PARALLEL_ONLY_HISTORY_RUNS = 20
PARALLEL_ONLY_FILE_THRESHOLD = 2
PARALLEL_ONLY_TAG = "parallel-only"


def _full_tests_rung(report) -> tuple[bool, dict] | None:
    """`(ok, data)` of one parsed `gate.json`'s FULL `tests` rung, green or red, or
    None. `_green_full_tests_data`'s filter (no `REUSED`, no `partial`) minus the
    verdict: a red run that listed a flinch listed it all the same."""
    if not isinstance(report, dict):
        return None
    for rung in report.get("rungs") or []:
        if not isinstance(rung, dict) or rung.get("name") != "tests":
            continue
        if str(rung.get("detail") or "").startswith("REUSED"):
            return None
        data = rung.get("data")
        if not isinstance(data, dict) or "partial" in data:
            return None
        return bool(rung.get("ok")), data
    return None


def _parallel_only_history(node_ids: list[str],
                           exclude_round: str | None = None) -> tuple[dict[str, int], int]:
    """`({node: k}, n)`: of the newest `n` (at most `PARALLEL_ONLY_HISTORY_RUNS`)
    full `tests` rungs other than this round's, how many listed each node under
    `parallel_only_failures`.

    Accountability, never a verdict: a serial re-run that passes still passes, and
    this only says whether the flinch is a first or the 34th. Fail-open — an
    unreadable store is `({node: 0, ...}, 0)`, and the detail prints exactly that.
    """
    counts = {n: 0 for n in node_ids}
    try:
        rounds_dir = S.ROUNDS_DIR
        dirs = (sorted((d for d in rounds_dir.iterdir() if d.is_dir()),
                       key=lambda d: d.name, reverse=True)
                if rounds_dir.is_dir() else [])
    except OSError:
        return counts, 0
    runs = 0
    for d in dirs[:max(0, int(PYTEST_SKIP_BASE_SCAN_CAP))]:
        if runs >= PARALLEL_ONLY_HISTORY_RUNS:
            break
        if exclude_round and d.name == exclude_round:
            continue
        try:
            row = _full_tests_rung(json.loads((d / "gate.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if row is None:
            continue
        runs += 1
        listed = row[1].get("parallel_only_failures") or []
        if isinstance(listed, list):
            for n in counts:
                if n in listed:
                    counts[n] += 1
    return counts, runs


def _flinch_record(counts: dict, round_id: str | None) -> tuple[list[str], dict[str, int], int]:
    """The rung's parallel-only nodes, and — when there are any — their history,
    written into `counts` as `parallel_only_history` / `parallel_only_history_runs`
    so the row a reader queries carries the same numbers the detail prints."""
    flinched = counts.get("parallel_only_failures") or []
    if not flinched:
        return flinched, {}, 0
    history, runs = _parallel_only_history(flinched, round_id)
    counts["parallel_only_history"] = history
    counts["parallel_only_history_runs"] = runs
    return flinched, history, runs


def _name_flinched(ids: list[str], history: dict[str, int], runs: int) -> str:
    """`_name_ids` over the flinched nodes, each with its own count beside it."""
    return _name_ids([f"{n} ({history.get(n, 0)} of the last {runs} full runs)"
                      for n in ids])


# ── pre-flight reports the CLI reader cannot express ─────────────────────────
# These live at the foot of the module for the same reason the three functions above it
# do: `architecture/*.md` anchors sentences into this file by line number, and
# `tests/test_architecture_coverage_doc_claims.py` refuses an anchor that stops landing
# inside the definition its own sentence names. Appending here moves no anchor above.
#
# Why a second shape exists at all. `behaviour_exhibit --candidate` scores a TURN-level
# predicate over the session store, so a rule about a single tool argument — "does this
# Bash call's args carry the aggregator credential" — cannot be written as a candidate spec
# in the first place. SM_20261127_142043 replayed that predicate by hand over the same
# corpus the shipped scan reads and published its own report: 0 firings over 40,850
# recorded tool arguments, and 1 firing over 1 planted synthetic argument. The old reader
# projected all of that as nulls, because its only two other answers are `absent` (nobody
# ran a replay) and `unreadable` (somebody ran one and the artifact was lost), and neither
# is true here. That null block is why #4074 step 5's corpus sat at zero usable rows across
# 3,049 `gate.json` files while a real replay sat unread in the round directory beside it.

#: The manual report's populations. One row each, per the shape SM_20261127_142043 wrote.
PREPLAY_MANUAL_ROWS_KEY = "rows"

#: The accepted NAMES for the planted-control row, matched against its `id` or `units` with
#: punctuation folded to spaces. `planted control` is what SM_20261127_142043's
#: `id: "planted-control"` folds to; a bare `planted` is accepted as the whole name for a
#: report that labels its control row with nothing else.
PREPLAY_CONTROL_NAMES = ("planted control", "control", "planted")

#: How many of an unrecognised report's top-level keys the refusal names, so a reader can
#: fix the artifact without opening it. Sorted, so the line is stable across runs.
PREPLAY_UNKNOWN_KEYS_SHOWN = 8

#: The three shapes a block can name. `projection` is the block saying which one it read:
#: a figure with no shape beside it cannot be audited, because the two shapes disagree
#: about what a zero means (see `_manual_preplay_block`).
PREPLAY_SHAPE_CLI = "cli"
PREPLAY_SHAPE_MANUAL = "manual"
PREPLAY_SHAPE_UNKNOWN = "unknown"

#: The one line the gate prints per round, before which every state word sits. Greppable by
#: design: #4074 step 5's qualifying-round tally is a count over these lines.
PREPLAY_LINE_PREFIX = "pre-flight:"


def preplay_skeleton(*, projection: str, status: "str | None", report_path: str) -> dict:
    """A block with every figure key present and every figure None.

    All three projections start here, because the round record is read BY KEY:
    `tests/test_automod_gate.py` asserts each name in `PRE_REPLAY_FIELDS` is in the block
    whatever the artifact said, and a shape that omitted a key would read as a broken reader
    rather than as a report that could not answer. `gated_on` is None in every one of them.
    """
    return {
        "predicate_path": None, "candidate_id": None, "in_git_index": None,
        "source": None, "corpus_fingerprint": None, "units_scanned": None,
        "matches": None, "firing_rate": None, "status": status,
        "planted_control": {"ok": None, "status": None, "traces": []},
        "representability": None, "tree": None, "cache_hit": None,
        "measured_at": None, "report_path": report_path, "gated_on": None,
        "projection": projection,
    }


def row_count(value) -> "int | None":
    """A manual row's `n` or `fired` as an int, or None when it is not a count.

    The one manual report on disk writes `n` as an int and `fired` as a STRING (`"0"`,
    `"1"`), and its `firing_rate` as the string `"0/40850"` — so the obvious parser,
    `float(row["firing_rate"])`, dies on the exact artifact this branch exists to read, and
    the rate is derived from the two counts instead. A value that is neither an int nor an
    int-shaped string returns None, never 0: a 0 here would publish a measured-looking
    firing rate that nobody measured.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            got = float(text)
        except ValueError:
            return None
        return int(got) if got.is_integer() else None
    return None


def is_planted_control_row(row: dict) -> bool:
    """Whether a hand-replayed row IS the planted control, judged on its `id` and `units`.

    Two ways to get this wrong, failing in opposite directions. The per-row `planted` key
    cannot be the test: in SM_20261127_142043 it is free prose ("a synthetic Bash argument
    carrying the committed stand-in under the header") and it stands on the 40,850-record
    row, so keying on its presence would take the corpus for the control and publish a
    firing rate of 1.0. But matching the word anywhere is the worse error: a scanned row
    whose units read "recorded tool arguments, planted stand-ins excluded" would then BE the
    control, and its 40,850 units would leave the denominator without a sound — the same
    mixed-population error this function exists to prevent, caused by its own test. So the
    NAME is what counts: `id` or `units` has to begin with one of `PREPLAY_CONTROL_NAMES`,
    which is what a control row does and a measured population does not. A report that names
    its control some other way gets `planted_control.ok: null` and a status saying none was
    found, which is visible, and never silently loses units.
    """
    for key in ("id", "units"):
        text = re.sub(r"[^a-z0-9]+", " ", str(row.get(key) or "").lower()).strip()
        if any(text == name or text.startswith(name + " ")
               for name in PREPLAY_CONTROL_NAMES):
            return True
    return False


def alt_shape_preplay_block(rep: dict, path: Path) -> dict:
    """Project a report that is not the CLI's own shape. Never raises."""
    rows = rep.get(PREPLAY_MANUAL_ROWS_KEY)
    if isinstance(rows, list):
        return manual_preplay_block(rep, rows, path)
    return unknown_preplay_block(rep, path)


def manual_preplay_block(rep: dict, rows: list, path: Path) -> dict:
    """Project a hand-replayed report, whose figures live in `rows[]` — one row per population.

    `units_scanned` sums `n` over the NON-control rows only. SM_20261127_142043 scanned
    40,850 recorded tool arguments and one planted synthetic argument: two different units,
    so 40,851 is a denominator no rate was computed on, and a reader who recomputes the
    published fraction from the block's halves gets `0/40851` — the mixed-population error
    `app/behaviour_exhibit.py` refuses by withholding the rate wholesale.

    A manual zero IS published, which is where this shape deliberately differs from the CLI
    one. `behaviour_exhibit` nulls a zero rate because for a *proposed* predicate, matching
    nothing means the instrument never showed it can catch anything. A hand replay of a
    guard that is already shipped is answering the opposite question — would it have blocked
    an argument it should not have — and its report says so in its own rows
    (`"firing_rate": "0/40850"`). The projection reproduces the fraction the row published
    rather than inventing a withhold policy for somebody else's artifact, and it withholds
    on the one condition the CLI reader withholds on too: no control that fired, no rate.

    The control is derived, not read: this shape has no `planted_control` mapping, so the
    row that names the control (`is_planted_control_row`) with `fired >= 1` is what makes it
    `ok`. No such row is `ok: None` with a status that says the report carried no control —
    never `ok: False`, which would accuse an instrument of failing a test it was never given.
    """
    block = preplay_skeleton(projection=PREPLAY_SHAPE_MANUAL, status="measured",
                             report_path=str(path))
    parsed = [(row_count(r.get("n")), row_count(r.get("fired")), r)
              for r in rows if isinstance(r, dict)]
    control = [(n, f, r) for n, f, r in parsed if is_planted_control_row(r)]
    scanned = [(n, f, r) for n, f, r in parsed if not is_planted_control_row(r)]

    ns = [n for n, _f, _r in scanned]
    fires = [f for _n, f, _r in scanned]
    units = sum(ns) if ns and all(v is not None for v in ns) else None
    matches = sum(fires) if fires and all(v is not None for v in fires) else None
    block["units_scanned"] = units
    block["matches"] = matches
    # `units` is 0 here only for an empty or wholly unreadable scan, and a 0 denominator has
    # no rate: `None`, not the 0.0 that a truthiness test would have let through.
    block["firing_rate"] = (round(matches / units, 6)
                            if units and matches is not None else None)
    block["measured_at"] = rep.get("ts") or rep.get("measured_at")
    # The hand report's two prose fields are its own caveats — what was replayed, and that
    # the corpus was needles-only — and they are the difference between 0/40850 meaning
    # "the guard is safe" and meaning "the guard was never offered a live credential".
    block["instrument"] = rep.get("instrument")
    block["instrument_state"] = rep.get("state")

    if len(control) > 1:
        # Two populations claim to be the control. Choosing the first would decide the
        # denominator by row order, and the rate would look like a measurement. The figures
        # stay, the rate is withheld, and the row names say which two the report has to fix.
        block["planted_control"] = {
            "ok": None,
            "status": (f"{len(control)} rows name the planted control: "
                       f"{[str(r.get('id') or r.get('units')) for _n, _f, r in control]}"),
            "traces": []}
        block["status"] = ("instrument failure: more than one row names the planted control, "
                           "so no denominator can be chosen between them")
        block["firing_rate"] = None
    elif control:
        n, fired, row = control[0]
        ok = fired is not None and fired >= 1
        block["planted_control"] = {
            "ok": ok,
            "status": ("fired" if ok else
                       ("DID NOT FIRE" if fired is not None else "unreadable `fired`")),
            "traces": [{"name": str(row.get("id") or row.get("units") or "planted-control"),
                        "matched": fired, "n": n,
                        "firing_rate": row.get("firing_rate")}]}
        if not ok:
            block["status"] = ("instrument failure: the planted control row did not fire, "
                               "so this predicate cannot catch the thing it claims to catch")
    else:
        block["planted_control"] = {
            "ok": None, "status": "no planted-control row in the report", "traces": []}
        block["status"] = ("instrument failure: the report names no planted-control row, so "
                           "its rate is unmeasured rather than zero")
    if units is None or matches is None:
        block["status"] = (f"unreadable row counts: `n` or `fired` is not a count in "
                           f"{len(parsed)} row(s)")
    elif not block["planted_control"]["ok"]:
        # One rule across both shapes: a published rate means a control that fired. The
        # counts stay, because they are what an unproven instrument is evidence OF, and the
        # withhold is what stops a never-tested predicate's zero from being summed into
        # #4074 step 5's tally as though it were a measurement of safety.
        block["firing_rate"] = None
    return block


def unknown_preplay_block(rep: dict, path: Path) -> dict:
    """Name a report that is neither shape, instead of projecting it as silence.

    Before #4796 a mapping with no `candidate` key produced the same all-null block as one
    whose `candidate` was present but empty, so "the replay found nothing" and "the gate has
    never seen this artifact" were one shape in `gate.json`. The figures stay null — there is
    nothing honest to fill — but `projection: "unknown"` and a status naming the keys present
    make it a fact about the document rather than a fact about the corpus.
    """
    keys = sorted(str(k) for k in rep)[:PREPLAY_UNKNOWN_KEYS_SHOWN]
    return preplay_skeleton(
        projection=PREPLAY_SHAPE_UNKNOWN,
        status=(f"unrecognised report shape: no `candidate` mapping and no "
                f"`{PREPLAY_MANUAL_ROWS_KEY}[]` list — top-level keys present: {keys}"),
        report_path=str(path))


def pre_replay_report_line(block: "dict | str") -> str:
    """One line naming this round's pre-flight state, for the log and for no verdict.

    Printed from `Gate.run`'s `finally` exactly once per round, whatever the diff: every
    state has to be countable, including `absent`, because the only thing #4074 step 5 needs
    before it can rule on a firing-rate bar is a tally of how many rounds published one.
    Nothing parses this line — the block itself is the record — so `gated_on` is restated
    here to keep the publish-only rule in front of anyone reading a gate's stdout.
    """
    if isinstance(block, str):
        # The two string states carry the publish-only clause too. `absent` is the state a
        # reader is most likely to assume cost something — no pre-flight ran, so maybe the
        # round was refused for that — and it is the state #4074 step 5 has to count.
        return f"{PREPLAY_LINE_PREFIX} {block} gated_on=None"
    projection = block.get("projection") or PREPLAY_SHAPE_UNKNOWN
    ctl = block.get("planted_control")
    ctl_state = "not-supplied"
    if isinstance(ctl, dict):
        ctl_state = {True: "ok", False: "did-not-fire"}.get(ctl.get("ok"), "not-supplied")
    line = (f"{PREPLAY_LINE_PREFIX} {projection} units_scanned={block.get('units_scanned')} "
            f"firing_rate={block.get('firing_rate')} planted={ctl_state} gated_on=None")
    if projection == PREPLAY_SHAPE_UNKNOWN:
        line += f" status={block.get('status')}"
    return line


# ── the #4932 guardrail findings, read out of rung 0's buckets ─────────────
# Both helpers live at the FOOT of this file on purpose, not beside the rung that
# calls them. `scripts/automod/spec.py` line numbers are cited by
# `tests/test_architecture_coverage_doc_claims.py`'s `THREAT_AUTOMOT_ANCHORS` and by
# T-24 in `architecture/threat-model.md`, and so is `rung_review`'s own line here —
# the tuple's comment says the re-point is owed "in the same commit", and the last
# six rounds that moved it spent a suite run finding the arithmetic. Inserting
# inside `rung_preflight` would move `rung_review` and owe those three places; a
# two-line in-place edit to its return arms plus these definitions below
# `rung_review` costs nothing. The bucket key is spelled literally here rather than
# imported, because rung 0 must not become unimportable if the registry module is
# the thing that broke, and `test_the_gate_record_key_is_the_registrys_constant`
# pins the two spellings together.

def _shrink(buckets: dict) -> dict:
    """The guardrail findings for this round's gate record, or `{}`.

    `spec.check_scope` records every reduction or unreadable guardrail it found
    under `guardrail_shrink` in its buckets. In the shipped `report_only` mode that
    is the whole of what happens to it: the round is not refused, and the finding
    lands in `gate.json` under this rung as a named, deterministic entry — one a
    reader can tell apart from the `review` rung's model findings two rungs down,
    which is the point #4932 exists for.
    """
    found = list(buckets.get("guardrail_shrink") or [])
    return {"guardrail_shrink": found} if found else {}


def _shrink_note(buckets: dict) -> str:
    """What to append to the preflight detail so the finding is not only in the JSON.

    A gate record nobody opens is a finding nobody reads. The note names the count
    and the first finding verbatim; the full list is in `data["guardrail_shrink"]`.
    """
    found = list(buckets.get("guardrail_shrink") or [])
    if not found:
        return ""
    more = f" (+{len(found) - 1} more)" if len(found) > 1 else ""
    return f"; guardrail_shrink: {found[0]}{more}"


# --------------------------------------------------------------------------- #
# 2026-12-24 (gate-tests review): the `tests` rung's queue, fast tier and wall
# budgets. Appended at the foot so no line a doc or test cites above moves.
# `architecture/automod.md` §4.2g holds the account and the measurements.
# --------------------------------------------------------------------------- #

#: The two `blocker_kind` values this rung produces (COMMON contract with the
#: autocode reaper, which honours `retry_after_s` and charges no re-gate attempt
#: for `tests_lock_timeout`).
BLOCKER_TESTS_LOCK = "tests_lock_timeout"
BLOCKER_SUITE_INFRA = "suite_infra"

#: How many recent `tests` holds (rung seconds minus `lock_wait_s`) size the queue
#: and the suite timeout, and the figure used when the ledger has fewer than
#: `TESTS_HOLD_MIN_SAMPLES` of them.
TESTS_HOLD_SAMPLES = 40
TESTS_HOLD_MIN_SAMPLES = 5
TESTS_HOLD_DEFAULT_S = 1200.0
#: The whole queue's outer bound (`automod.gate.tests_lock_max_wait_s`). Past the
#: derived wait the gate keeps queueing only while the holder is alive and inside
#: `1.25 x` the longest recent hold; this caps even that.
TESTS_LOCK_HARD_MAX_S = 7200.0

#: The parallel full run's timeout (`automod.gate.suite_timeout_s`, 0 = derived):
#: `1.5 x` the p90 recent hold, never under the old 1800 s literal, never over the cap.
SUITE_TIMEOUT_FLOOR_S = 1800.0
SUITE_TIMEOUT_CAP_S = 5400.0
SUITE_TIMEOUT_P90_FACTOR = 1.5

#: One wall budget over the serial re-ask AND the reconfirm repeats
#: (`automod.gate.reask_budget_s`). Before, each re-asked FILE had its own 1800 s.
REASK_BUDGET_S = 1800.0
#: A re-ask or reconfirm call is not started with less than this left.
REASK_MIN_CALL_S = 20.0

#: Below this share of the recent median `collected`, a parallel run whose every
#: failure passed its serial re-ask is not laundered to green (finding 10).
EARLY_END_FRACTION = 0.9

#: The fast tier (`automod.gate.fast_tier`): the direct affected-test selection plus
#: always-run rails, run before the full suite and outside `gate-tests.lock`.
FAST_TIER_DEFAULTS = {
    "enabled": True,
    "workers": 4,
    "max_files": 160,
    "timeout_s": 900,
    # 18 of the 20 transitive shadow misses (2026-12-09..23) sat in two files. Only
    # the cheap one (it reads the round's diff) is a rail; the architecture
    # doc-claims file costs ~6 min serially per green round (config.yaml says why).
    "rails": ["tests/test_skill_lint_size.py"],
}


def _quantile(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    return float(s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))])


def _recent_tests_holds(ledger=None, limit: int = TESTS_HOLD_SAMPLES) -> list[float]:
    """Seconds the newest `tests` rungs held `gate-tests.lock`, newest first.

    A hold is the rung's `seconds` minus its `lock_wait_s` — the only two figures
    every non-reused `tests` row has carried since #4834. A reused rung never
    queued, and a blocked one (a lock timeout among them) never held, so both are
    skipped: a starved row must not size the next queue by its own starvation.
    """
    holds: list[float] = []
    for row in reversed(_predating_ledger_tail(ledger)):
        if row.get("event") != "gate" or row.get("rung") != "tests":
            continue
        if row.get("reused") or row.get("external_blocker"):
            continue
        secs, waited = row.get("seconds"), row.get("lock_wait_s")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in (secs, waited)):
            continue
        hold = float(secs) - float(waited)
        if hold > 0:
            holds.append(hold)
            if len(holds) >= limit:
                break
    return holds


def _holder_age(holder: dict | None) -> float | None:
    from datetime import datetime
    try:
        since = datetime.fromisoformat(str((holder or {}).get("since")))
        return max(0.0, time.time() - since.timestamp())
    except (TypeError, ValueError):
        return None


def _holder_progressing(path: Path, ceiling: float) -> bool:
    """Whether `gate-tests.lock` is held by a live process inside a normal hold.

    The payload is rewritten by every `acquire`, so while the flock is held it names
    the holder. Alive (`pid_alive`) and holding for less than `ceiling` seconds is
    what "making progress" can mean from outside; a holder past the longest hold
    the ledger has seen is not waited on further.
    """
    holder = S.read_lock_payload(path)
    if not holder or not S.pid_alive(holder.get("pid") or 0):
        return False
    age = _holder_age(holder)
    return age is not None and age < float(ceiling)


def _tests_lock_budget(gate) -> dict:
    """How long this gate queues for `gate-tests.lock`, from recent hold times.

    `SERIAL_MAX_WAIT` (2400 s) was set when "a full suite is ~6 min"; a hold is now
    p50 ~19 min, p90 ~39 min (ledger, 14 days to 2026-12-24), so one holder plus one
    waiter ahead outlasted it and 21 rungs in two weeks failed `LockHeld`. The wait
    is `max(SERIAL_MAX_WAIT, 2 x p90 hold)`; past it the queue goes on while the
    holder is alive and inside `1.25 x` the longest recent hold, up to
    `tests_lock_max_wait_s`. With fewer than `TESTS_HOLD_MIN_SAMPLES` holds on the
    ledger the constant alone applies.
    """
    holds = _recent_tests_holds()
    floor = float(getattr(gate, "SERIAL_MAX_WAIT", Gate.SERIAL_MAX_WAIT))
    try:
        hard = float(_gate_cfg("tests_lock_max_wait_s", TESTS_LOCK_HARD_MAX_S)
                     or TESTS_LOCK_HARD_MAX_S)
    except (TypeError, ValueError):
        hard = TESTS_LOCK_HARD_MAX_S
    enough = len(holds) >= TESTS_HOLD_MIN_SAMPLES
    h50 = _quantile(holds, 0.5) if enough else None
    h90 = _quantile(holds, 0.9) if enough else None
    hmax = max(holds) if enough else None
    max_wait = max(floor, 2.0 * h90) if h90 else floor
    max_wait = min(max_wait, max(hard, floor))
    return {"max_wait": round(max_wait, 1), "hard_max": round(max(hard, max_wait), 1),
            "hold_p50": round(h50 or TESTS_HOLD_DEFAULT_S, 1),
            "hold_p90": round(h90, 1) if h90 else None,
            "hold_ceiling": round(max(1.25 * hmax, floor) if hmax else floor, 1),
            "samples": len(holds)}


def _suite_timeout(gate=None) -> float:
    """The parallel full run's timeout: `suite_timeout_s`, or derived from holds.

    The literal 1800 was a cliff the growing suite was walking toward (hold p90
    2345 s, max 3362 s over 14 days); a timeout there is now `suite_infra`, not the
    round's failure, but a run killed at 1800 s still judged nothing.
    """
    try:
        cfg = float(_gate_cfg("suite_timeout_s", 0) or 0)
    except (TypeError, ValueError):
        cfg = 0.0
    if cfg > 0:
        return cfg
    holds = _recent_tests_holds()
    h90 = _quantile(holds, 0.9) if len(holds) >= TESTS_HOLD_MIN_SAMPLES else None
    derived = SUITE_TIMEOUT_P90_FACTOR * h90 if h90 else SUITE_TIMEOUT_FLOOR_S
    return float(min(SUITE_TIMEOUT_CAP_S, max(SUITE_TIMEOUT_FLOOR_S, derived)))


# After this gate takes `gate-tests.lock`, the previous holder released it on a
# green suite but still owes a merge (20-80 s of merge + land ahead of them). The
# next gate's suite would start on the OLD base and land chases via
# `promote._regate_after_move`. Measured on 2026-12-24: 6 of 19 chases in 7 days
# (209 min) went through exactly this window. The settle wait gives the previous
# round a bounded window to merge; if live HEAD moved while we waited, the gate
# re-runs from preflight so static/pyright/frontend are judged on the rebased
# tree. The budget is derived from recent lock-hold samples, never unbounded.
SETTLE_BEFORE_SUITE_MIN_S = 20.0
SETTLE_BEFORE_SUITE_MAX_S = 120.0
SETTLE_BEFORE_SUITE_POLL_S = 2.0


def _competing_rounds(gate) -> list[str]:
    """Round ids that could still merge onto live main after this gate's lock.

    A round whose `gate.json` is `ok` and names the head its worktree still holds
    has passed its gate but not landed. A live `land-*` lock holder is mid-landing.
    Both are the rounds whose merge could move live HEAD under this gate's suite.
    """
    out = []
    try:
        others = S.round_gates_unlanded(exclude=gate.round_id)
    except Exception:  # noqa: BLE001 — an unreadable round is not a gate
        others = []
    if others:
        out.extend(others)
    try:
        land = S.landing_lock()
    except Exception:  # noqa: BLE001
        land = None
    if land and str(land.get("owner") or "").startswith("land-"):
        owner = str(land.get("owner"))
        rid = owner[5:] if owner.startswith("land-") else owner
        if rid and rid not in out:
            out.append(rid)
    return out


def _settle_before_suite(gate, lock) -> dict:
    """Wait briefly for a previous round to finish merging after we took the lock.

    Called AFTER `lock.acquire_wait` succeeded and BEFORE `fn()` (the suite) runs.
    If another round has a just-passed gate or a live land marker, wait a bounded,
    sample-derived time for live HEAD to stop moving. If HEAD moved during the
    wait, set `gate._restart_from_preflight` so `Gate.run` re-runs the ladder from
    preflight (rebasing first) while this gate keeps its FIFO queue ticket.

    Returns a data dict to ride on the tests rung: `settle_wait_s`, `settle_rounds`,
    `head_moved_during_settle`, `restart_from_preflight`.
    """
    data: dict = {"settle_wait_s": 0.0, "settle_rounds": []}
    try:
        others = _competing_rounds(gate)
    except Exception:  # noqa: BLE001 — a probe is never the verdict
        others = []
    data["settle_rounds"] = others
    if not others:
        return data

    # Budget derived from recent lock-hold samples: the merge window is a fraction
    # of a suite hold, so a fraction of the p50 hold with a floor and cap.
    holds = _recent_tests_holds()
    h50 = _quantile(holds, 0.5) if len(holds) >= TESTS_HOLD_MIN_SAMPLES else None
    base = h50 if h50 else SETTLE_BEFORE_SUITE_MIN_S * 6.0
    budget = min(SETTLE_BEFORE_SUITE_MAX_S, max(SETTLE_BEFORE_SUITE_MIN_S,
                                                0.10 * float(base)))
    try:
        budget = float(_gate_cfg("settle_before_suite_s", budget) or budget)
    except (TypeError, ValueError):
        pass
    budget = min(SETTLE_BEFORE_SUITE_MAX_S, max(SETTLE_BEFORE_SUITE_MIN_S, budget))

    live_head_before = _run(["git", "-C", str(gate.live), "rev-parse", "HEAD"]
                            ).stdout.strip()
    started = time.time()
    deadline = started + budget
    while time.time() < deadline:
        time.sleep(SETTLE_BEFORE_SUITE_POLL_S)
        try:
            still = _competing_rounds(gate)
        except Exception:  # noqa: BLE001
            still = others
        if not still:
            break
    waited = time.time() - started
    data["settle_wait_s"] = round(waited, 1)
    live_head_after = _run(["git", "-C", str(gate.live), "rev-parse", "HEAD"]
                           ).stdout.strip()
    if live_head_after and live_head_before and live_head_after != live_head_before:
        data["head_moved_during_settle"] = {"from": live_head_before,
                                            "to": live_head_after}
        gate._restart_from_preflight = True
        data["restart_from_preflight"] = True
    return data


def _reask_budget() -> float:
    try:
        return float(_gate_cfg("reask_budget_s", REASK_BUDGET_S) or REASK_BUDGET_S)
    except (TypeError, ValueError):
        return REASK_BUDGET_S


def _release_tests_lock(gate) -> None:
    """Release `gate-tests.lock` if this gate holds it (idempotent)."""
    lock = getattr(gate, "_tests_lock", None)
    if lock is not None:
        try:
            lock.release()
        finally:
            gate._tests_lock = None


def _lock_timeout_verdict(exc: "S.LockHeld", budget: dict) -> tuple[bool, str, dict]:
    waited = float(getattr(exc, "waited_s", 0.0) or 0.0)
    ahead = int(getattr(exc, "ahead", 0) or 0)
    holder = getattr(exc, "holder", None) or {}
    age = _holder_age(holder) or 0.0
    retry = int(min(3600, max(60, max(0.0, budget["hold_p50"] - age)
                              + ahead * budget["hold_p50"])))
    who = str(holder.get("owner") or "an unknown holder")
    detail = (f"{BLOCKER_TESTS_LOCK}: queued {waited:.0f}s for gate-tests.lock behind {who} "
              f"({ahead} more waiting ahead) — the queue, not your diff; nothing was "
              f"judged and no attempt is spent. Gate again after ~{retry}s.")
    return False, detail, {
        "external_blocker": True, "external_failures": [],
        "external_reason": "tests lock queue", "blocker_kind": BLOCKER_TESTS_LOCK,
        "retry_after_s": retry, "lock_wait_s": round(waited, 1),
        "lock_queue_ahead": ahead, "lock_holder": who, "lock_budget": budget}


def _suite_infra_verdict(exc: BaseException, why: str) -> tuple[bool, str, dict]:
    timeout = getattr(exc, "timeout", None)
    said = f" after {float(timeout):.0f}s" if timeout else ""
    detail = (f"{BLOCKER_SUITE_INFRA}: {why}{said} ({type(exc).__name__}) — the suite run "
              f"did not finish, so this rung judged nothing about the diff. Gate again "
              f"on a quieter box.")
    return False, detail, {
        "external_blocker": True, "external_failures": [],
        "external_reason": "suite infrastructure", "blocker_kind": BLOCKER_SUITE_INFRA,
        "retry_after_s": 300}


def _tests_under_queue(gate, fn) -> tuple[bool, str, dict]:
    """The `tests` rung under `gate-tests.lock`: queue, fast tier, wait, run, release.

    #5420: after a restart_from_preflight signal the lock is still held by this
    gate (Gate.run did not release it). Reuse `gate._tests_lock` rather than
    enqueueing again behind our own held lock, which would deadlock the queue.
    """
    held = getattr(gate, "_tests_lock", None)
    if held is not None:
        # Already hold the lock from the first pass; skip queue acquisition.
        try:
            ok, detail, data = fn()
        except subprocess.TimeoutExpired as exc:
            ok, detail, data = _suite_infra_verdict(exc, "a pytest run timed out")
        finally:
            _release_tests_lock(gate)
        return ok, detail, {**(data or {}), "lock_reused_after_restart": True}
    lock = S.Lock(S.GATE_TESTS_LOCK_PATH, owner=f"gate-{gate.round_id}")
    ticket = None
    try:
        ticket = lock.enqueue()
    except Exception:  # noqa: BLE001 — no queue place is the old unordered poll
        ticket = None
    try:
        try:
            tier = _fast_tier(gate)
        except Exception as exc:  # noqa: BLE001 — a tier is never the verdict
            tier = {"ran": False, "skipped": f"error: {type(exc).__name__}: {exc}"[:300]}
        verdict = tier.pop("verdict", None)
        if verdict is not None:
            ok, detail, data = verdict
            return ok, detail, {**(data or {}), "fast_tier": tier, "lock_wait_s": 0.0}
        budget = _tests_lock_budget(gate)
        started = time.time()
        kwargs = {"hard_max": budget["hard_max"],
                  "keep_waiting": lambda _w: _holder_progressing(
                      lock.path, budget["hold_ceiling"])}
        if ticket is not None:
            kwargs["ticket"] = ticket
        try:
            lock.acquire_wait(budget["max_wait"], **kwargs)
        except S.LockHeld as exc:
            ticket = None                      # consumed by `acquire_wait`
            ok, detail, data = _lock_timeout_verdict(exc, budget)
            if tier:
                data["fast_tier"] = tier
            return ok, detail, data
        ticket = None
        gate._tests_lock = lock
        waited = time.time() - started
        # After taking the lock, give a previous round a bounded window to finish
        # merging before we start our suite on what may be a stale base (#5420).
        try:
            settle = _settle_before_suite(gate, lock)
        except Exception as exc:  # noqa: BLE001 — a probe is never the verdict
            settle = {"settle_wait_s": 0.0,
                      "settle_error": f"{type(exc).__name__}: {exc}"[:200]}
        # If live HEAD moved during the settle wait, the suite we are about to run
        # would be judged on a stale base. KEEP the lock (and therefore the FIFO
        # place) and signal a restart from preflight; Gate.run re-runs the ladder
        # (preflight rebases first). The second pass reuses gate._tests_lock instead
        # of enqueueing behind our own held lock.
        if getattr(gate, "_restart_from_preflight", False):
            detail = ("restart_from_preflight: live HEAD moved while waiting for a "
                      "competing round to merge after taking gate-tests.lock; "
                      "re-running the ladder from preflight so every earlier rung "
                      "is judged on the rebased tree")
            data = {"external_blocker": False, "restart_from_preflight": True,
                    "lock_wait_s": round(waited, 1), **settle}
            if tier:
                data["fast_tier"] = tier
            return False, detail, data
        try:
            ok, detail, data = fn()
        except subprocess.TimeoutExpired as exc:
            ok, detail, data = _suite_infra_verdict(exc, "a pytest run timed out")
        finally:
            _release_tests_lock(gate)
            try:
                lock.release()
            except Exception:  # noqa: BLE001
                pass
        out = {**(data or {}), "lock_wait_s": round(waited, 1), **settle}
        if tier:
            out["fast_tier"] = tier
        return ok, detail, out
    finally:
        if ticket is not None:
            ticket.close()


def _reask_by_node(node_ids: list[str], runner, deadline: float) -> dict:
    """Re-run failing nodes serially, one pytest per FILE, by node id (finding 1).

    The re-ask used to re-run every failing FILE whole: `test_architecture_coverage_
    doc_claims.py` took 373 s serially to confirm 10 red nodes, and rung p50 was
    1,063 s with no doc-claims file re-run against 2,224 s with both. By node id it
    asks only what failed. A file is still run whole when one of its failures has
    no `::` (a collection error: the file IS the node) or when the by-node call
    resolved nothing (pytest exit 4 on an id it cannot find, which runs NOTHING —
    #2999's shape). `runner(targets, label, timeout) -> (done, text, counts)`.

    One deadline over every call. A file that cannot be started inside it, or whose
    call times out, is in `timed_out`: its nodes stay red for the base probe and the
    reconfirm to attribute — a re-ask exists only to clear load flakes, and not
    asking is never a pass.
    """
    by_file: dict[str, list[str]] = {}
    for nid in node_ids:
        by_file.setdefault(nid.split("::", 1)[0], []).append(nid)
    runs, no_verdict, timed_out, whole = [], [], [], []
    for f, ids in by_file.items():
        by_node = all("::" in i for i in ids)
        attempts = [(list(ids), f"rerun-{Path(f).name}")] if by_node else []
        attempts.append(([f], f"rerun-{Path(f).name}" + ("-whole" if by_node else "")))
        result = None
        for tgt, label in attempts:
            left = deadline - time.time()
            if left < REASK_MIN_CALL_S:
                break
            try:
                done, text, counts = runner(tgt, label,
                                            min(float(Gate.SERIAL_RERUN_CEILING_S), left))
            except subprocess.TimeoutExpired:
                break
            resolved = not (done.returncode == 4 or (done.returncode != 0
                                                     and not counts.get("collected")))
            if resolved or tgt == [f]:
                result = (done, text, counts)
                if tgt == [f] and by_node:
                    whole.append(f)
                break
        if result is None:
            timed_out.append(f)
            continue
        done, text, counts = result
        runs.append((f, done, text, counts))
        if done.returncode != 0 and not counts.get("collected"):
            no_verdict.append(f)
    return {"runs": runs, "no_verdict": no_verdict, "timed_out": timed_out,
            "whole_file": whole}


def _fast_tier_cfg() -> dict:
    raw = _gate_cfg("fast_tier", None)
    cfg = dict(FAST_TIER_DEFAULTS)
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if v is not None})
    elif raw is False or str(raw).strip().lower() in ("off", "false", "0", "no"):
        cfg["enabled"] = False
    return cfg


def fast_tier_rails(cfg: dict | None = None) -> list[str]:
    """The always-run rails, as configured (also read by the selection shadow)."""
    rails = (cfg or _fast_tier_cfg()).get("rails") or []
    return [str(r) for r in rails if isinstance(r, str) and r.strip()]


def _fast_tier(gate) -> dict:
    """A small tripwire run before the full suite; `{"verdict": ...}` fails fast.

    The full suite stays the verdict on green. What runs here is the DIRECT
    affected-test selection (`affected_tests.select`) plus the always-run rails, at
    `fast_tier.workers` parallelism, before `gate-tests.lock` is taken — the queue
    is where rounds lose most time (lock wait p90 ~20 min), and the rung holds its
    queue ticket meanwhile. A failure is believed only the way the full run's is:
    red-set nodes are not the round's, the rest are re-asked by node, probed at base
    and reconfirmed (`_tests_failed`), and only a CONCLUSIVE new failure fails the
    rung here. Anything else — green, pre-existing, flaky, unattributable, a
    timeout — proceeds to the full suite. Skipped when the selection would be a
    forced full run, is larger than `max_files`, or the rung is a delta-only run.
    """
    cfg = _fast_tier_cfg()
    if not cfg.get("enabled"):
        return {"ran": False, "skipped": "off"}
    changed = list(getattr(getattr(gate, "report", None), "changed_paths", None) or [])
    if not changed:
        return {"ran": False, "skipped": "no changed paths recorded"}
    if gate._tests_delta_only() is not None:
        return {"ran": False, "skipped": "delta-only partial run"}
    try:
        landing = S.landing_lock()
    except Exception:  # noqa: BLE001
        landing = None
    if landing and str(landing.get("owner") or "") == f"land-{gate.round_id}":
        # The promoter's under-lock re-gate: this diff already passed a full run,
        # and the tier's minutes would be spent holding the landing.
        return {"ran": False, "skipped": "landing re-gate"}
    started = time.time()
    sel = _affected_tests.select(Path(gate.worktree), changed)
    # #5435: compute the rails BEFORE either skip path. A forced full run used
    # to return here before the rails were even listed, so the tier's only
    # shipped rail (tests/test_skill_lint_size.py) never ran on ~17% of rounds
    # (the selection shadow rows counted 30 of 178 forced full runs
    # 2026-12-17..24). The max_files skip fired after the rails were merged
    # into `files` but skipped the whole run with them. Now each skip path
    # falls through to a rails-only run when at least one rail file is present,
    # under the same failure-belief rules as the full tier; with no rail file
    # present the skip is exactly as it was.
    rails = [r for r in fast_tier_rails(cfg) if (Path(gate.worktree) / r).is_file()]
    max_files = int(cfg.get("max_files") or FAST_TIER_DEFAULTS["max_files"])
    narrowed = ""
    if sel.get("full_run"):
        if not rails:
            return {"ran": False, "skipped": f"forced full run: {sel.get('reason')}"[:300],
                    "seconds": round(time.time() - started, 1)}
        files = sorted(rails)
        narrowed = f"rails only (forced full run: {sel.get('reason')})"[:300]
    else:
        files = sorted(set(sel.get("direct") or []) | set(rails))
        if not files:
            return {"ran": False, "skipped": "empty selection"}
        if len(files) > max_files:
            if not rails:
                return {"ran": False, "skipped": f"{len(files)} files > max_files {max_files}",
                        "seconds": round(time.time() - started, 1)}
            files = sorted(rails)
            narrowed = f"rails only ({len(files)} files > max_files {max_files})"[:300]
    workers, _why = gate._test_workers()
    workers = max(1, min(int(cfg.get("workers") or 1), workers, len(files)))
    timeout = float(cfg.get("timeout_s") or FAST_TIER_DEFAULTS["timeout_s"])
    summary = {"ran": True, "files": len(files), "rails": len(rails),
               "direct": len(sel.get("direct") or []), "workers": workers}
    if narrowed:
        summary["narrowed"] = narrowed
    base_cmd = [str(gate.python), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                "-m", TESTS_MARK_EXPR]
    env = gate._child_env(isolate_home=True)
    if (Path(gate.worktree) / "web" / "node_modules" / ".bin" / "vite").exists():
        env[FRONTEND_PINS_ENV] = "1"
    par = ["-n", str(workers), "--dist", "loadfile"] if workers > 1 else []
    try:
        r = _run(base_cmd + par + files, cwd=gate.worktree, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {**summary, "outcome": "timeout", "seconds": round(time.time() - started, 1)}
    text = r.stdout + r.stderr
    if r.returncode == 0:
        return {**summary, "outcome": "green", "seconds": round(time.time() - started, 1)}
    node_ids, _refused = _split_node_ids(text, gate.worktree)
    if not node_ids:
        return {**summary, "outcome": f"no node named (exit {r.returncode})",
                "seconds": round(time.time() - started, 1)}
    known = _fresh_red_set_nodes(gate)
    pre = [n for n in node_ids if n in known]
    ask = [n for n in node_ids if n not in known]
    deadline = time.time() + max(REASK_MIN_CALL_S, timeout - (time.time() - started))

    def runner(targets, _label, to):
        done = _run(base_cmd + list(targets), cwd=gate.worktree, env=env, timeout=to)
        out = done.stdout + done.stderr
        return done, out, _parse_pytest_summary(out)
    res = _reask_by_node(ask, runner, deadline)
    text2 = "\n".join(t for _f, _d, t, _c in res["runs"])
    named = set(_failed_node_ids(text2, gate.worktree))
    stuck = set(res["timed_out"]) | set(res["no_verdict"])
    still = sorted({n for n in named}
                   | {n for n in ask if n.split("::", 1)[0] in stuck} | set(pre))
    summary["failed"] = node_ids[:EVENT_ID_CAP_FAST]
    if not still:
        return {**summary, "outcome": "flinched under load, passed serially",
                "seconds": round(time.time() - started, 1)}
    counts = _merge_pytest_counts([c for _f, _d, _t, c in res["runs"]])
    counts["workers"] = 1
    ok, detail, data = gate._tests_failed(text2 + ("\n" + text if (pre or stuck) else ""),
                                          counts, files, node_ids=still,
                                          reconfirm_deadline=deadline + REPEAT_TIMEOUT,
                                          file_red_tree=False)
    summary["seconds"] = round(time.time() - started, 1)
    new = list((data or {}).get("new_failures") or [])
    if (not ok and new and not (data or {}).get("unattributed_failures")
            and not (data or {}).get("reconfirm_skipped")):
        summary.update(outcome="failed fast", new=new[:EVENT_ID_CAP_FAST])
        tier_label = "rails only" if narrowed else "fast tier"
        lead = (f"{tier_label} ({len(files)} affected test file(s), {summary['seconds']:.0f}s, "
                f"before the full suite): ")
        return {**summary, "verdict": (False, _clip_detail(lead + str(detail)),
                                       {**(data or {}), "fast_tier_verdict": True})}
    summary["outcome"] = ("pre-existing or flaky only" if ok else "not conclusive")
    return summary


#: How many node ids the compact `fast_tier` summary on the ledger row carries.
EVENT_ID_CAP_FAST = 20


def _fresh_red_set_nodes(gate, *, exclude_own: bool = False) -> set[str]:
    """Nodes recorded as failing at this gate's base, within `red_set_max_age_s`.

    `exclude_own`: an entry this same round last wrote (its fast tier's probe) is
    not independent evidence, so it counts as nothing known."""
    try:
        entry = S.read_red_set(gate.base, float(_gate_cfg("red_set_max_age_s",
                                                          RED_SET_MAX_AGE_S)))
    except Exception:  # noqa: BLE001 — a cache is not the gate
        entry = None
    if exclude_own and entry and str(entry.get("by") or "") == str(gate.round_id):
        return set()
    return set((entry or {}).get("nodes") or [])


#: The fixed word a session-ended-early refusal carries (finding 10).
EARLY_END_REFUSED = "parallel session ended early"


def _early_end_refusal(collected: int, median: int, node_ids: list[str]) -> dict:
    """Why a parallel run whose every failure passed its re-ask is NOT green.

    Shaped like `_refused_whole_suite_rerun`'s answer so `rung_tests` routes it the
    same way (`whole_suite_rerun_refused`). External (`suite_infra`): the run that
    would have judged the rest of the suite did not happen, which says nothing
    about the diff either way, and `EXTERNAL_RETRY_CAP` bounds a wrong guess.
    """
    return {
        "reason": EARLY_END_REFUSED,
        "detail": (f"{EARLY_END_REFUSED}: it ran {collected} tests against a recent median "
                   f"of {median} (under {EARLY_END_FRACTION:.0%}), and its {len(node_ids)} "
                   f"failure(s) passed a serial re-ask — so the unrun rest is unjudged, not "
                   f"green. Gate again on a quieter box."),
        "data": {"external_blocker": True, "external_failures": [],
                 "external_reason": "suite infrastructure",
                 "blocker_kind": BLOCKER_SUITE_INFRA, "retry_after_s": 300,
                 "serial_rerun": "refused", "early_end": True,
                 "collected": collected, "collected_median": median,
                 "parallel_failing_nodes_total": len(node_ids)},
    }


def _confirm_for_filing(self, nodes: list[str], known_red: set[str]
                        ) -> tuple[list[str], list[str], str]:
    """`(to_file, unconfirmed, note)`: a second base sample before a red-tree filing.

    Finding 4: a node the base probe reproduced ONCE was final — cached for 6 h and
    filed as a `high` red-tree item. 6 of the 38 red-tree items created 2026-12-09..23
    named only a node other runs record as flaky. A node this rung's probe answered
    for the first time (not already in the red set from an earlier round) is asked
    at base once more, by node, in a fresh worktree and data root; only a node that
    fails both samples is filed. An unconfirmed node is still not the round's — it
    did reproduce at base — it is just not filed. Filing is never the verdict, so an
    inconclusive second sample files nothing new. Only on the production tree
    (`_files_red_tree`); `automod.gate.red_tree_second_sample: false` files on one.
    """
    if not _gate_cfg("red_tree_second_sample", True) or not self._files_red_tree():
        return list(nodes), [], ""
    fresh = [n for n in nodes if n not in known_red]
    if not fresh:
        return list(nodes), [], ""
    failed, note = _failures_at_base(
        self.python, self.live, self.base, fresh, W.round_dir(self.round_id),
        self._child_env(isolate_home=True), by_node=True, missing_file="omit")
    confirmed = set(failed) if _probe_conclusive(note) else set()
    to_file = [n for n in nodes if n in known_red or n in confirmed]
    unconfirmed = [n for n in fresh if n not in confirmed]
    return to_file, unconfirmed, f"second base sample: {note}"


Gate._confirm_for_filing = _confirm_for_filing


def _delta_has_dependents(gate, files: list[str]) -> bool:
    """Whether a test file OTHER than `files` imports one of them or names its path.

    Finding 9: 26 test files import another test module, and the delta-only partial
    run re-ran the changed file alone. The direct affected-test selection answers
    exactly this question (imports, read by AST, plus mentions of the path or its
    dotted name). Fails toward the full run: an error is a dependent.
    """
    try:
        sel = _affected_tests.select(Path(gate.worktree), list(files))
    except Exception:  # noqa: BLE001
        return True
    if sel.get("full_run"):
        return True
    return bool(set(sel.get("direct") or []) - set(files))


def _promoted_round_ids(ledger=None) -> set[str]:
    """Round ids with a `promoted` row in the ledger (the current file, not archives).

    A substring pre-filter keeps this to the ~200 matching lines of a ~27 MB file, so
    the lineage baseline (`_predating_baseline`) pays milliseconds, not a full parse.
    Unreadable is the empty set: then no row is a baseline and the lineage rule falls
    back to its count rail, the posture it already takes with no baseline.
    """
    path = S.LEDGER_PATH if ledger is None else Path(ledger)
    out: set[str] = set()
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                if b'"promoted"' not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("event") == "promoted" \
                        and row.get("round_id"):
                    out.add(str(row["round_id"]))
    except OSError:
        return set()
    return out


#: Finding 3's ownership rule needs this many prior full runs before "never flinched"
#: means anything.
OWNED_FLINCH_MIN_RUNS = 5


def _owned_flinches(gate, flinched: list[str], history: dict[str, int],
                    runs: int) -> tuple[list[str], str]:
    """`(owned, mode)`: parallel-only nodes that are this round's own (finding 3).

    A node that failed under parallel load and passed its serial re-ask is owned when
    it flinched in NONE of the last `runs` (>= `OWNED_FLINCH_MIN_RUNS`) full runs and
    lives in a file this round touched (a node the round added is in such a file by
    construction). `automod.gate.own_parallel_flinch`: `advisory` (ships) names them
    as the round's in the detail and on the ledger row (`parallel_only_owned`) and
    passes; `enforce` fails the rung on them; `off` computes nothing.

    Why advisory and not enforce: replayed over the 3,136 full runs in the rounds
    store (2026-09-27..12-23), the rule names 18 rounds, and in only 8 did the node
    flinch again in the next 20 runs — 10 of 18 would have been false failures.
    """
    mode = str(_gate_cfg("own_parallel_flinch", "advisory") or "off").strip().lower()
    if mode not in ("advisory", "enforce") or not flinched or runs < OWNED_FLINCH_MIN_RUNS:
        return [], mode
    try:
        touched = gate._touched_paths()
    except Exception:  # noqa: BLE001 — no diff known, nothing owned
        touched = set()
    return [n for n in flinched
            if not history.get(n) and n.split("::", 1)[0] in touched], mode


# Stale line citations, refused at `static` (architecture/testing.md,
# "Re-anchoring line citations").
# --------------------------------------------------------------------------- #

#: `automod.gate.stale_citations`: "enforce" refuses a diff that leaves a line
#: citation pointing at a line the diff moved; "advisory" records it in the rung's
#: detail and data and refuses nothing; "off" skips the check.
STALE_CITATIONS_DEFAULT = "enforce"


def _stale_citations_verdict(worktree: Path, base: str, head: str | None):
    """`(ok, detail, data)` for the citations this diff left stale, or None when off.

    Over 30 days to 2026-12-24, 112 of 216 failed `tests` rungs named a doc-claims node
    and 59 failed on nothing else; most of those were `path:NNN` citations an insert had
    moved, found 25 minutes into the suite. `scripts.automod.reanchor` computes the same
    answer from the diff in seconds, so a stale citation is refused here, with the exact
    command, while the turn still has the time to run it. Read-only: the check runs the
    tool as a dry run against the committed head and never touches the round's commit,
    and it reads no clock. A citation the tool cannot map (its line was rewritten) is
    named in the detail but never refuses: only the suite can say whether the rail still
    reads it. A check that cannot run is recorded and passes — it is an accelerator in
    front of the `tests` rung, which still grades every rail.

    Two kinds of citation the first evening of enforcement got wrong (2026-12-24) are
    the tool's to tell apart, and the detail names them because the remedy is the same
    command: a number an earlier commit of this round re-anchored, stale again since
    the code moved, and a frozen citation (`reanchor.FROZEN_CITATIONS`: a dated record,
    such as the line the autonomy-jobs §Review log gives for `app/autonomy.py`) the
    round re-pointed. A frozen citation the round left alone is never asked for — that
    request is what set this rung against the `review` rung in round
    SM_20261225_012135.
    """
    mode = str(_gate_cfg("stale_citations", STALE_CITATIONS_DEFAULT) or "off").lower()
    if mode not in ("enforce", "advisory"):
        return None
    try:
        from scripts.automod import reanchor as RA
        rep = RA.run(Path(worktree), base, head or "HEAD", apply=False)
    except Exception as exc:  # noqa: BLE001 — the tests rung is still the verdict
        return True, f"stale-citation check did not run ({type(exc).__name__}: {exc})", {
            "stale_citations": {"status": "unevaluated", "error": str(exc)[:300]}}
    rewrites = [f"{r.citation.citing}:{r.citation.lineno} `{r.citation.text}` -> "
                f"{r.new_a}" + (f"-{r.new_b}" if r.new_b is not None else "")
                for r in rep.rewrites]
    unmapped = [f"{p.citation.citing}:{p.citation.lineno} `{p.citation.text}` "
                f"({p.detail.reason})" for p in rep.blocking]
    again = sum(1 for r in rep.rewrites if getattr(r, "why", "") == "renumbered")
    restored = sum(1 for r in rep.rewrites if getattr(r, "why", "") == "frozen")
    data = {"stale_citations": {"status": "evaluated", "mode": mode,
                                "stale": len(rewrites), "unmapped": len(unmapped),
                                "renumbered": again, "frozen_repointed": restored,
                                "frozen_left": int(getattr(rep, "frozen", 0) or 0),
                                "examples": rewrites[:10],
                                "unmapped_examples": unmapped[:10]}}
    command = f"python3 -m scripts.automod.reanchor --base {rep.base[:12]} --apply"
    hand = (f"; {len(unmapped)} more cite a line this diff rewrote and need a hand "
            f"re-point (first: {unmapped[0]})") if unmapped else ""
    kinds = "; ".join(k for k in (
        f"{again} were re-anchored by an earlier commit of this round and the code has "
        f"moved since" if again else "",
        f"{restored} are frozen citations (a dated record, reanchor.FROZEN_CITATIONS) "
        f"this diff re-pointed, which go back" if restored else "") if k)
    kinds = f" ({kinds}; the same command fixes them)" if kinds else ""
    if rewrites and mode == "enforce":
        return False, (f"{len(rewrites)} line citation(s) still point at lines this diff "
                       f"moved (first: {'; '.join(rewrites[:3])}){kinds}. Run `{command}` in "
                       f"the worktree, commit, and gate again{hand}"), data
    if rewrites:
        return True, f"advisory: {len(rewrites)} stale line citation(s) — `{command}`{hand}", data
    return True, (hand[2:] if hand else ""), data
