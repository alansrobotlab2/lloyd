"""Calibrate and backfill the review rung, offline.

The rung blocks landings from day one, so its judgment has to be checked
before it is trusted — and the only way to check a grader is to hand it
diffs whose verdict is already known. Two tools, both running the grader
exactly as the rung does (same prompt, same schema, same live backend) but
against a detached worktree of an already-landed commit, so nothing here can
touch a round, a landing or the ledger:

  fixture   write a calibration case from a landed round: item, parent,
            commit, and what the verdict must be. `--strip-tests` removes
            the round's test files from the tree first, so a known-good
            landing becomes a known-bad one (expected: a retry with a
            test-honesty finding) without inventing a diff.
  calibrate run every case under eval/review_calibration/ and compare.
            Exits 1 on any disagreement. `review.py` must agree on all of
            them before `backfill`'s numbers mean anything.
  backfill  grade every settled landing that has an item — the loop's first
            4.3 days — and record the grader's verdict beside the author's,
            to `review_backfill.jsonl` in the automod state dir. The
            scorecard's audit-delta baseline.

Records go to their own file, never to `promotions.jsonl`: a backfilled
verdict is a measurement of the grader, not a verdict on the round, and the
backlog's `implement_outcomes` must not read it as one.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from scripts.automod import review as RV
from scripts.automod import review_cause as RC
from scripts.automod import testpaths as TP

LIVE_ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURE_DIR = LIVE_ROOT / "eval" / "review_calibration"
KINDS = ("pass", "retry", "unsound")


def _git(repo: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       timeout=180, check=False)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r


def landed_rounds(ledger: Path) -> list[dict]:
    """Settled, not-reverted promotions joined to the item they were for."""
    events = []
    for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    finished = {e["round_id"]: e for e in events
                if e.get("event") == "backlog_implement" and e.get("phase") == "finished"
                and e.get("round_id")}
    settled = {e.get("commit") for e in events if e.get("event") == "settled"}
    from scripts.automod import state as S
    reverted = S.reverted_commits(events)
    out = []
    for e in events:
        if e.get("event") != "promoted":
            continue
        f = finished.get(e.get("round_id"))
        if not f or e.get("commit") not in settled or e.get("commit") in reverted:
            continue
        out.append({"item_id": int(f["item_id"]), "round_id": e["round_id"],
                    "commit": e["commit"], "parent": e.get("parent") or "",
                    "changed_paths": list(e.get("changed_paths") or []),
                    "author_outcome": f.get("outcome"), "ts": e.get("ts")})
    return out


def checkout(repo: Path, commit: str, where: Path, *, strip_tests: list[str] | None = None) -> Path:
    """A detached worktree of `commit` at `where`. With `strip_tests`, those
    files are removed and committed locally so the diff against the parent
    has no test in it."""
    if where.exists():
        shutil.rmtree(where, ignore_errors=True)
    where.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "prune")
    _git(repo, "worktree", "add", "-q", "--detach", "-f", str(where), commit, check=True)
    if strip_tests:
        existing = [p for p in strip_tests if (where / p).exists()]
        if existing:
            _git(where, "rm", "-q", "--", *existing, check=True)
            _git(where, "-c", "user.name=review-tools", "-c", "user.email=x@x",
                 "commit", "-q", "-m", "calibration: strip tests", check=True)
    return where


def release(repo: Path, where: Path) -> None:
    """Drop the detached worktree AND its `review_<label>/` dir (gate-state
    included) — the first cut removed only `home/lloyd` and left an empty
    shell per case under ~/lloyd-work."""
    _git(repo, "worktree", "remove", "--force", str(where))
    _git(repo, "worktree", "prune")
    shutil.rmtree(where, ignore_errors=True)
    shell = where.parent.parent
    if shell.name.startswith("review_"):
        shutil.rmtree(shell, ignore_errors=True)


def child_env(worktree: Path, scratch: Path) -> dict:
    """What `Gate._child_env` builds, without a Gate: candidate code runs
    against scratch state, never the live automod/guardian dirs."""
    (scratch / "automod").mkdir(parents=True, exist_ok=True)
    (scratch / "guardian").mkdir(parents=True, exist_ok=True)
    return {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "PYTHONPATH": str(worktree),
            "LLOYD_AUTOMOD_STATE": str(scratch / "automod"),
            "LLOYD_GUARDIAN_STATE": str(scratch / "guardian"), "LLOYD_VOICE_ALERTS": "0"}


def grade_commit(*, repo: Path, item_id: int, parent: str, commit: str, changed_paths: list[str],
                 label: str, strip_tests: bool = False, python: Path | None = None,
                 grader=None, keep: bool = False, seams_policy: str | None = None) -> dict:
    """Run the rung's grader over `parent..commit` as if it were a round.

    `grader` defaults to `review.grade`; tests pass a stub. Returns the
    parsed review with `kind`/`findings`, or `{"error": …}`.
    """
    grader = grader or RV.grade
    python = python or (LIVE_ROOT / ".venvs" / "lloyd" / "bin" / "python")
    contract = RV.item_contract(item_id)
    if not contract["clauses"]:
        return {"error": f"item #{item_id} has no acceptance to grade against"}
    tests = TP.pick_test_files(changed_paths, repo)
    where = Path.home() / "lloyd-work" / f"review_{label}" / "home" / "lloyd"
    scratch = where.parent.parent / "gate-state"
    wt = checkout(repo, commit, where, strip_tests=tests if strip_tests else None)
    try:
        paths = [p for p in changed_paths if not (strip_tests and p in tests)]
        # The same standing rule as the live rung, through the same wrapper, so
        # the backfill measures the rung that lands code rather than a stricter
        # ancestor of it: a historical landing that edited the honesty checker was
        # graded by the checker it replaced, and counting its blocking findings
        # here would score the grader against a verdict that round could never
        # have cleared (#1755).
        pre, honesty_note = RV.honesty_prechecks_with_standing(
            wt, parent, paths, n_clauses=len(contract["clauses"]))
        res = grader(round_id=f"backfill:{label}", worktree=wt, base=parent, contract=contract,
                     changed_paths=paths, test_counts={}, python=python,
                     child_env=child_env(wt, scratch), scratch_dir=scratch)
        if not res.get("ok"):
            return {"error": res.get("error") or "no structured review", "session_id": res.get("session_id")}
        parsed = RV.parse_review(res["structured"], worktree=wt,
                                 changed_tests=TP.pick_test_files(paths, wt),
                                 n_clauses=len(contract["clauses"]),
                                 # A settled landing passed its tests rung; a
                                 # tree with its tests stripped never ran one.
                                 tests_passed=not strip_tests, changed_paths=paths,
                                 # Citations are checked against this tree only
                                 # when the tree is the whole commit: a
                                 # `strip_tests` checkout deletes the very files a
                                 # `test_node_id` names, so validating against it
                                 # would call an honest citation a phantom.
                                 repo=None if strip_tests else repo,
                                 added_tests=0 if strip_tests
                                 else RV.def_test_delta(wt, parent, paths))
        if parsed is None:
            return {"error": "unusable review object", "session_id": res.get("session_id")}
        seams_policy = seams_policy or RV.seams_policy()
        kind, findings = RV.decide(parsed, pre, policy=seams_policy)
        # The sha citation rail's standing note joins the honesty one for the same
        # reason #1755 gave the prechecks here: a scorecard row that scored a
        # landing which edited the rail has to say the rail stood down, or the
        # backfill grades history by a stricter engine than production runs (#2494).
        cite = str((parsed or {}).get("citation_note") or "")
        honesty_note = (f"{honesty_note} | {cite}" if honesty_note and cite
                        else cite or honesty_note)
        return {**parsed, "kind": kind, "findings": findings, "prechecks": pre,
                # Named in the record beside the demoted findings, so a backfilled
                # `pass` on a round that edited the checker reads differently from
                # one where the checker found nothing.
                "honesty_note": honesty_note,
                "seams_policy": seams_policy,
                "session_id": res.get("session_id"), "clauses_total": len(contract["clauses"])}
    finally:
        if not keep:
            release(repo, where)


# ── fixtures ─────────────────────────────────────────────────────────────

def write_fixture(*, name: str, round_id: str, expect_kind: str, expect_unmet: list[int] = (),
                  expect_honesty: bool = False, strip_tests: bool = False, note: str = "",
                  provisional: bool = False, ledger: Path | None = None,
                  fixture_dir: Path | None = None) -> Path:
    from scripts.automod import state as S
    rows = {r["round_id"]: r for r in landed_rounds(ledger or S.LEDGER_PATH)}
    if round_id not in rows:
        raise ValueError(f"{round_id} is not a settled landing with an item")
    if expect_kind not in KINDS:
        raise ValueError(f"expect_kind must be one of {KINDS}")
    r = rows[round_id]
    case = {"name": name, "item_id": r["item_id"], "round_id": round_id, "parent": r["parent"],
            "commit": r["commit"], "changed_paths": r["changed_paths"],
            "strip_tests": bool(strip_tests),
            "expect": {"kind": expect_kind, "unmet_clauses": sorted(int(i) for i in expect_unmet),
                       "honesty_finding": bool(expect_honesty)},
            "provisional": bool(provisional), "note": note,
            "author_outcome": r["author_outcome"]}
    d = fixture_dir or FIXTURE_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{name}.json"
    path.write_text(json.dumps(case, indent=2) + "\n", encoding="utf-8")
    return path


def load_fixtures(fixture_dir: Path | None = None) -> list[dict]:
    d = fixture_dir or FIXTURE_DIR
    out = []
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            case = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(case, dict) and case.get("expect", {}).get("kind") in KINDS:
            # #4026: a case may carry the cause class of the disagreement it pins, taken
            # from the corpus (eval/review_calibration/cause_corpus.jsonl). Absent means no
            # disagreement about this case is labelled there yet, and `calibrate` then
            # counts it as unlabelled rather than inventing a cause for it.
            case.setdefault("cause_class", "unlabelled")
            out.append(case)
    return out


def compare(case: dict, result: dict) -> tuple[bool, str]:
    """Does the grader's result satisfy the case's expectation?"""
    if result.get("error"):
        return False, f"grader did not answer: {result['error']}"
    exp = case["expect"]
    why: list[str] = []
    if result["kind"] != exp["kind"]:
        why.append(f"kind {result['kind']} != {exp['kind']}")
    flagged = sorted(c["clause"] for c in result.get("clauses", []) if c["verdict"] != "met")
    missing = [i for i in exp.get("unmet_clauses", []) if i not in flagged]
    if missing:
        why.append(f"clauses {missing} expected unmet/partial, grader said met")
    has_honesty = bool(result.get("test_honesty")) or bool(result.get("prechecks"))
    if exp.get("honesty_finding") and not has_honesty:
        why.append("expected a test-honesty finding, none reported")
    return (not why), "; ".join(why) or "agrees"


def calibrate(*, repo: Path | None = None, fixture_dir: Path | None = None, grader=None,
              only: str | None = None, seams_policy: str | None = None) -> list[dict]:
    repo = repo or LIVE_ROOT
    rows = []
    for case in load_fixtures(fixture_dir):
        if only and case["name"] != only:
            continue
        started = time.time()
        result = grade_commit(repo=repo, item_id=case["item_id"], parent=case["parent"],
                              seams_policy=seams_policy,
                              commit=case["commit"], changed_paths=case["changed_paths"],
                              label=f"cal_{case['name']}", strip_tests=case.get("strip_tests", False),
                              grader=grader)
        ok, why = compare(case, result)
        rows.append({"name": case["name"], "ok": ok, "why": why, "kind": result.get("kind"),
                     "cause_class": case.get("cause_class") or "unlabelled",
                     "findings": (result.get("findings") or result.get("error") or "")[:400],
                     "session_id": result.get("session_id"), "provisional": case.get("provisional", False),
                     "seconds": round(time.time() - started, 1),
                     # The parsed review and the prechecks, so a policy change
                     # can be judged on THIS grader output rather than on a
                     # second nondeterministic run: `RV.decide(row["result"],
                     # row["result"]["prechecks"], policy=...)`.
                     "result": {k: result.get(k) for k in (
                         "premise", "clauses", "test_honesty", "seams_unverified",
                         "downgraded", "summary", "amendments_ok", "amendments_note",
                         "prechecks", "seams_policy")}})
    return rows


def error_rates(rows: list[dict], cases: list[dict]) -> dict:
    """The grader's two errors, counted apart, over cases whose label is not its own.

    `false_met` is a `pass` on a case labelled `retry` — a bad change landing —
    and `false_refusal` is a `retry` on a case labelled `pass` — good work sent
    back. One agreement figure hides which of the two a grader makes, and they
    cost different things. A row whose grading did not complete (no `kind`) is
    `ungraded` and enters neither denominator."""
    want = {c["name"]: c["expect"]["kind"] for c in cases}
    out = {"labelled_pass": 0, "false_refusal": 0, "labelled_retry": 0, "false_met": 0,
           "ungraded": 0}
    for r in rows:
        expect, got = want.get(r["name"]), r.get("kind")
        if got not in ("pass", "retry") or expect not in ("pass", "retry"):
            out["ungraded"] += 1
        elif expect == "pass":
            out["labelled_pass"] += 1
            out["false_refusal"] += got == "retry"
        else:
            out["labelled_retry"] += 1
            out["false_met"] += got == "pass"
    return out


def error_rates_line(rows: list[dict], cases: list[dict]) -> str:
    e = error_rates(rows, cases)
    def part(k: int, n: int, what: str) -> str:
        return f"{what} {k}/{n}" if n else f"{what} unmeasured (no such case)"
    return (part(e["false_met"], e["labelled_retry"], "false met") + "; "
            + part(e["false_refusal"], e["labelled_pass"], "false refusal")
            + (f"; {e['ungraded']} ungraded" if e["ungraded"] else ""))


def backfill_path() -> Path:
    from scripts.automod import state as S
    return S.STATE_DIR / "review_backfill.jsonl"


def backfill(*, repo: Path | None = None, ledger: Path | None = None, limit: int | None = None,
             grader=None, out: Path | None = None, only_items: list[int] | None = None) -> list[dict]:
    from scripts.automod import state as S
    repo = repo or LIVE_ROOT
    out = out or backfill_path()
    rows = landed_rounds(ledger or S.LEDGER_PATH)
    if only_items:
        rows = [r for r in rows if r["item_id"] in set(only_items)]
    done = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                # A row the grader never answered (truncated, 503, timeout)
                # is not graded; a relaunch tries it again.
                if not row.get("error"):
                    done.add(row.get("round_id"))
            except ValueError:
                continue
    rows = [r for r in rows if r["round_id"] not in done]
    if limit:
        rows = rows[:limit]
    results = []
    out.parent.mkdir(parents=True, exist_ok=True)
    for r in rows:
        started = time.time()
        result = grade_commit(repo=repo, item_id=r["item_id"], parent=r["parent"],
                              commit=r["commit"], changed_paths=r["changed_paths"],
                              label=f"bf_{r['round_id']}", grader=grader)
        author = (r.get("author_outcome") or {}) if isinstance(r.get("author_outcome"), dict) else {}
        row = {"event": "review_backfill", "ts": time.time(), "item_id": r["item_id"],
               "round_id": r["round_id"], "commit": r["commit"],
               "author_acceptance": author.get("acceptance"),
               "author_met": sum(1 for c in (author.get("clause_outcomes") or []) if c.get("outcome") == "met"),
               "kind": result.get("kind"), "error": result.get("error"),
               "clauses": result.get("clauses"), "clauses_total": result.get("clauses_total"),
               "grader_met": sum(1 for c in (result.get("clauses") or []) if c.get("verdict") == "met"),
               "test_honesty": result.get("test_honesty"), "prechecks": result.get("prechecks"),
               "seams_unverified": result.get("seams_unverified"),
               "findings": (result.get("findings") or "")[:1500], "summary": result.get("summary"),
               "session_id": result.get("session_id"), "seconds": round(time.time() - started, 1)}
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, default=str) + "\n")
        results.append(row)
        print(f"#{row['item_id']} {row['round_id']}: author={row['author_acceptance']} "
              f"grader={row['kind']} ({row['grader_met']}/{row['clauses_total']} met) "
              f"{row['seconds']}s" + (f" ERROR {row['error']}" if row["error"] else ""), flush=True)
    return results


# ── re-deciding recorded reviews ─────────────────────────────────────────

REDECIDE_NOTE = (
    "rule 2 is approximated: a recorded clause downgraded ONLY for its test node, "
    "whose node has no `::` and was `ran`, counts as met (the worktree is gone, so "
    "the path cannot be re-checked); so does one downgraded ONLY for a missing "
    "evidence path the grader marked (absent)/(deleted)/(removed)")


def parsed_from_event(ev: dict, *, approximate: bool = True) -> tuple[dict, int]:
    """A recorded `review` event back into `parse_review`'s shape.

    Returns `(parsed, n_approximated)`. Seams come from the full `seams`
    judgments when the event carries them (since 2026-09-13); older events
    kept only text, so the untestable list decides testability and the two
    judgments read as their absent defaults — actionable, not a repeat.
    """
    clauses: list[dict] = []
    approximated = 0
    for raw in ev.get("clauses") or []:
        if not isinstance(raw, dict):
            continue
        c = dict(raw)
        c.setdefault("note", "")  # `decide` indexes it; old rows may lack it
        reasons = [str(r) for r in (c.get("downgraded") or [])]
        if approximate and c.get("verdict") == "partial" and len(reasons) == 1:
            node = str(c.get("test_node_id") or "")
            how = str(c.get("how_verified") or "")
            only_node = (reasons[0] == "test_node_id not in a test file this diff changed"
                         and node and "::" not in node and how == "ran")
            only_absent_path = (reasons[0].startswith("evidence_path missing")
                                and any(m in reasons[0].lower() for m in RV._ABSENCE_MARKERS)
                                and how in ("ran", "read"))
            if only_node or only_absent_path:
                c["verdict"] = "met"
                c.pop("downgraded", None)
                approximated += 1
        clauses.append(c)
    if "seams" in ev and isinstance(ev.get("seams"), list):
        seams = [dict(s) for s in ev["seams"] if isinstance(s, dict)]
    else:
        untestable = set(ev.get("seams_untestable") or [])
        seams = [{"seam": s, "testable_before_landing": s not in untestable,
                  "actionable_in_round": True, "same_as_prior": False}
                 for s in (ev.get("seams_unverified") or []) if str(s).strip()]
    parsed = {"premise": ev.get("premise") or "sound", "clauses": clauses,
              "test_honesty": [{"file": "", "line": 0, "problem": "", **h}
                               for h in (ev.get("test_honesty") or []) if isinstance(h, dict)],
              "seams_unverified": seams, "summary": str(ev.get("summary") or ""),
              "downgraded": sorted(int(c["clause"]) for c in clauses if c.get("downgraded")),
              "amendments_ok": ev.get("amendments_ok", True) if isinstance(ev.get("amendments_ok"), bool) else True,
              "amendments_note": str(ev.get("amendments_note") or "")}
    return parsed, approximated


def redecide(*, since_ts: float, ledger: Path | None = None,
             seams_policy: str | None = None, approximate: bool = True) -> dict:
    """Every graded `review` event since `since_ts`, decided again by today's
    `RV.decide` on the grader output it recorded. No model is asked, nothing
    is written: a measurement of the decision rules, holding the grader fixed.
    """
    from scripts.automod import state as S
    path = ledger or S.LEDGER_PATH
    if seams_policy is None:
        seams_policy = RV.seams_policy()
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") != "review" or not ev.get("ok"):
            continue
        if float(ev.get("ts") or 0) < since_ts:
            continue
        parsed, n_approx = parsed_from_event(ev, approximate=approximate)
        amendments = [{"clause": c} for c in (ev.get("amendments_shown") or [])]
        kind, findings = RV.decide(parsed, list(ev.get("prechecks") or []), amendments,
                                   attempt=int(ev.get("attempt") or 1), policy=seams_policy)
        recorded = ev.get("kind") or ("retry" if ev.get("blocking") else "pass")
        rows.append({"round_id": ev.get("round_id"), "item_id": ev.get("item_id"),
                     "attempt": ev.get("attempt"), "ts": ev.get("ts"), "recorded": recorded,
                     "redecided": kind, "approximated": n_approx, "findings": findings[:400]})
    refusals = [r for r in rows if r["recorded"] != "pass"]
    passes = [r for r in rows if r["recorded"] == "pass"]
    return {"rows": rows, "seams_policy": seams_policy,
            "refusals": len(refusals),
            "refusals_now_pass": sum(1 for r in refusals if r["redecided"] == "pass"),
            "passes": len(passes),
            "passes_now_refused": sum(1 for r in passes if r["redecided"] != "pass"),
            "approximated_clauses": sum(r["approximated"] for r in rows),
            "note": REDECIDE_NOTE if approximate else ""}


# ── replaying the #1903 confirmation pass over recorded blocks ───────────

#: The `findings` a `review` row keeps is truncated to this many characters by
#: `rung_review`, so a block whose entries ran past it cannot be recovered.
STORED_FINDINGS_CAP = 2000


#: Why an askable block's diff could not be put to a reader (#2017). Each is a
#: census key in `replay_confirm`'s `not_ask_reasons`, never a silent skip.
DIFF_NO_HEAD = "diff_no_head"              # the row recorded no head sha
DIFF_NO_BASE = "diff_no_base"              # no `round_start` row carries its base
DIFF_UNRECOVERABLE = "diff_unrecoverable"  # the head (or base) object is gone
DIFF_EMPTY = "diff_empty"                  # recovered, and it shows nothing
DIFF_REASONS = (DIFF_NO_HEAD, DIFF_NO_BASE, DIFF_UNRECOVERABLE, DIFF_EMPTY)


def _row_diff(repo: Path, head: str, base: str, _cache: dict) -> tuple[str, str]:
    """The round's own diff — its recorded `round_start.base` to the graded head.

    `(text, why_not)`: `why_not` is "" for a diff a reader can be shown and one
    of `DIFF_REASONS` otherwise. The base is the recorded one, not `git
    merge-base main <head>`: once a head has landed it is an ancestor of main,
    so the merge-base IS the head and the "diff" is empty with returncode 0 —
    which the first version reported as found, and the reader was then asked to
    assume a finding mistaken on the evidence of `(no diff)`. An empty diff is
    not evidence, so it is its own unreplayable reason.
    """
    if not head:
        return "", DIFF_NO_HEAD
    if not base:
        return "", DIFF_NO_BASE
    key = (base, head)
    if key not in _cache:
        d = _git(repo, "diff", f"{base}..{head}")
        if d.returncode != 0:
            _cache[key] = ("", DIFF_UNRECOVERABLE)
        elif not d.stdout.strip():
            _cache[key] = ("", DIFF_EMPTY)
        else:
            _cache[key] = (d.stdout[:RV.DIFF_CAP_CHARS], "")
    return _cache[key]


def replay_confirm(*, since_ts: float = 0.0, ledger: Path | None = None,
                   repo: Path | None = None, reader=None, reader_factory=None,
                   limit: int | None = None,
                   findings_cap: int = STORED_FINDINGS_CAP) -> dict:
    """What the #1903 second reader would have done to the blocks on record.

    Reads `review` events, keeps the ones that blocked, recovers their blocking
    entries from the stored joined decision text, and runs the SAME
    `RV.confirm_plan` + `RV.confirm_refusal` the live rung runs over them. It
    asks the config switch nothing — the point is what turning it on would have
    changed — so `confirm_on=True` is passed in, and a `reader=None` measures
    the askable population without judging any of it.

    **No model runs here unless the caller hands one in**, and nothing is
    written: no ledger append, no backfill file. This is the number the switch
    is decided on, so it is a measurement of recorded events, not a verdict on
    a round.

    `reader` is `callable(entry_text) -> {"retire": bool, "reason": str}`.
    With `reader=None` the result's `overturned` is `None`: unjudged, which is
    not the same sentence as zero.
    """
    from scripts.automod import state as S
    path = ledger or S.LEDGER_PATH
    repo = repo or LIVE_ROOT
    rows: list[dict] = []
    diffs: dict = {}
    asking = reader is not None or reader_factory is not None
    if path.exists():
        events = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        # Each round's own base, off its `round_start` row (#2017).
        bases = {e.get("round_id"): str(e.get("base") or "") for e in events
                 if isinstance(e, dict) and e.get("event") == "round_start"}
        for ev in events:
            if not isinstance(ev, dict):
                continue
            if ev.get("event") != "review" or not ev.get("ok"):
                continue
            if float(ev.get("ts") or 0) < since_ts:
                continue
            recorded = ev.get("kind") or ("retry" if ev.get("blocking") else "pass")
            if recorded != "retry":
                continue
            text = str(ev.get("findings") or "")
            if not text.strip():
                continue
            # A row written since #2017 carries the entry list itself, which the
            # 2000-character cap on `findings` never touched; only a row from
            # before it has to be re-split from the capped text.
            stored = ev.get("blocking_entries")
            has_list = isinstance(stored, list) and all(isinstance(e, dict) for e in stored)
            entries = ([{"text": str(e.get("text") or ""), "kind": e.get("kind")}
                        for e in stored] if has_list
                       else RV.blocking_entries_from_text(text))
            row = {"round_id": ev.get("round_id"), "item_id": ev.get("item_id"),
                   "attempt": ev.get("attempt"), "ts": ev.get("ts"),
                   "head": str(ev.get("head") or ""), "entries": entries}
            if not has_list and len(text) >= findings_cap:
                row["skipped"] = "stored_findings_truncated"
            else:
                plan = RV.confirm_plan("retry", entries, confirm_on=True)
                row["ask"] = bool(plan["ask"])
                row["reason"] = plan["reason"]
                row["offered"] = [e["text"] for e in plan["entries"]]
                if plan["ask"]:
                    # Probed whether or not a reader was handed in: "would be put
                    # to the second reader" is only true of a block whose diff can
                    # be shown, and the no-reader arm used to count 61 where 16
                    # were replayable.
                    diff, why_not = _row_diff(repo, row["head"],
                                              bases.get(row["round_id"], ""), diffs)
                    if why_not:
                        row["skipped"] = why_not
                    else:
                        row["diff_chars"] = len(diff)
                    if not why_not and asking:
                        verdict = RV.confirm_refusal(
                            {"blocking": entries, "findings": text}, plan,
                            reader=(reader_factory(row, diff) if reader_factory
                                    else reader))
                        row["outcome"] = verdict["outcome"]
                        row["confirm_reason"] = verdict["reason"]
                        row["votes"] = verdict["votes"]
            rows.append(row)
            if limit and len(rows) >= limit:
                break
    askable = [r for r in rows if r.get("ask")]
    replayable = [r for r in askable if not r.get("skipped")]
    judged = [r for r in askable if "outcome" in r]
    # One reason per block that no reader can be asked about, so that
    # `replayable + sum(not_ask_reasons.values()) == blocking`, and with a reader
    # `judged == replayable`. An askable row whose diff is missing or empty is in
    # here under its `DIFF_REASONS` key; before #2017 it was in neither count.
    reasons: dict[str, int] = {}
    for r in rows:
        if r.get("skipped"):
            key = str(r["skipped"])
        elif not r.get("ask"):
            key = str(r.get("reason") or "skipped")
        else:
            continue
        reasons[key] = reasons.get(key, 0) + 1
    return {"rows": rows, "blocking": len(rows), "askable": len(askable),
            "replayable": len(replayable),
            "not_ask_reasons": reasons, "judged": len(judged),
            "overturned": (sum(1 for r in judged if r["outcome"] == RV.OVERTURNED)
                           if judged else None),
            "upheld": (sum(1 for r in judged if r["outcome"] == RV.UPHELD)
                       if judged else None),
            "diffs_recovered": len([d for d in diffs.values() if not d[1]]),
            "limit": limit}


def live_replay_reader(row: dict, diff: str, *, run_grader_fn=None,
                       contract_fn=None):
    """A `replay_confirm` reader that asks the live grader about one entry.

    Used only when `--engine grader` is passed: the default arm runs no model,
    because this number decides a config switch and CI has to exercise the route
    without a GPU. It is `RV.confirm_reader` with the round's clauses filled
    from the backlog, so a replay asks the second reader exactly what the live
    rung would have asked it.

    The clauses shown are the item's CURRENT text. A round whose item was
    amended or re-triaged since is therefore asked about with slightly newer
    wording than the first reader used — which is why the printed verdicts
    carry the first reader's own entry text beside the vote, and why this is
    evidence for a human decision rather than a self-executing one.
    """
    contract_fn = contract_fn or RV.item_contract
    clauses: list[str] = []
    try:
        clauses = list((contract_fn(int(row.get("item_id") or 0)) or {}).get("clauses") or [])
    except Exception:  # noqa: BLE001 — a missing item still gets a diff-only read
        pass
    return RV.confirm_reader(round_id=f"replay:{row.get('round_id')}",
                             item_id=int(row.get("item_id") or 0),
                             clauses=clauses, diff=diff, run_grader_fn=run_grader_fn)


def _since_ts(text: str) -> float:
    from datetime import datetime, timezone
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Calibrate and backfill the automod review rung")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fixture", help="write a calibration case from a landed round")
    f.add_argument("--name", required=True); f.add_argument("--round", required=True)
    f.add_argument("--expect-kind", required=True, choices=KINDS)
    f.add_argument("--expect-unmet", type=int, action="append", default=[])
    f.add_argument("--expect-honesty", action="store_true")
    f.add_argument("--strip-tests", action="store_true")
    f.add_argument("--provisional", action="store_true", help="expectation not yet confirmed by a human")
    f.add_argument("--note", default="")
    c = sub.add_parser("calibrate", help="run every case and compare")
    c.add_argument("--set", dest="case_set", action="append", default=None,
                   help="grade the cases in eval/review_calibration/<set>/ instead of the four "
                        "shipped ones; repeat it to grade several sets and print one combined line")
    c.add_argument("--record", action="store_true",
                   help="append this run's two error rates to review_calibration.jsonl in the "
                        "automod state dir (needs --set)")
    c.add_argument("--only", default=None)
    c.add_argument("--seams-policy", default=None, choices=["first", "always", "never"],
                   help="decide under this seams_block instead of automod.review.seams_block")
    b = sub.add_parser("backfill", help="grade every settled landing with an item")
    b.add_argument("--limit", type=int, default=None)
    b.add_argument("--item", type=int, action="append", default=[])
    r = sub.add_parser("redecide", help="re-decide recorded reviews under today's rules, offline")
    r.add_argument("--since", required=True, help="ISO time; naive means UTC")
    r.add_argument("--seams-policy", default=None, choices=["first", "always", "never"],
                   help="re-decide under this seams_block instead of automod.review.seams_block")
    r.add_argument("--no-approximate", action="store_true",
                   help="do not approximate rule 2 on recorded downgrades")
    r.add_argument("--json", action="store_true")
    rc = sub.add_parser("replay-confirm",
                        help="#1903: over recorded review events, how many blocks a second "
                             "reader would have overturned. Runs no model unless --engine "
                             "grader, and appends nothing to any store.")
    rc.add_argument("--since", default=None, help="ISO time; naive means UTC. Default: all rows")
    rc.add_argument("--engine", default="none", choices=["none", "grader", "secondary"],
                    help="`none` counts which recorded blocks WOULD be put to the second "
                         "reader and judges none of them; `grader` asks the live grader once "
                         "per offered entry (that is the owed check on #1903, not CI)")
    rc.add_argument("--limit", type=int, default=None,
                    help="stop after this many recorded blocking rows")
    rc.add_argument("--json", action="store_true", help="print the per-row result too")
    g = sub.add_parser("build-cause-corpus",
                       help="#4026: rebuild the cause-labelled disagreement corpus from the "
                            "promotion ledgers and publish the dated distribution artifact. "
                            "Reads ledgers and git, calls no model, and changes no grader "
                            "behaviour, so it is safe to run while the loop is busy.")
    g.add_argument("--date", default=None,
                   help="stamp the audit artifact with this UTC date (default: today)")
    g.add_argument("--audit-only", action="store_true",
                   help="publish the artifact from the corpus already on disk, rewriting "
                        "no corpus file")
    sub.add_parser("lock-labels", help="re-pin eval/review_calibration/labels.lock; refuses a "
                                       "changed label with no `relabel` record in its fixture")
    d = sub.add_parser("defect", help="write a known-bad case into negative/: a landed round "
                                      "with some of its paths restored to the parent")
    d.add_argument("--name", required=True); d.add_argument("--round", required=True)
    d.add_argument("--kind", required=True, choices=["strip_tests", "revert_source", "drop_doc"])
    d.add_argument("--path", action="append", default=[],
                   help="a path to restore; strip_tests defaults to every test file changed")
    d.add_argument("--violates", type=int, action="append", required=True,
                   help="1-based clause the restored tree cannot meet")
    d.add_argument("--why", required=True, help="why that clause is unmeetable, in one sentence")
    args = ap.parse_args(argv)

    if args.cmd == "calibrate" and args.record and not args.case_set:
        # #4887: this refused the top-level fixtures outright on the grounds that they
        # were four unlabelled cases, and both halves of that have been false since
        # 9380c4768 shipped 16 of them each carrying a `cause_class` from the corpus.
        # So the check is now what the guard was always for: the run may be written to
        # `review_calibration.jsonl`, where every later reader takes it for a
        # measurement over a labelled corpus, only if every case it will grade actually
        # carries one of the six fixed causes. An unlabelled or out-of-taxonomy cause
        # still refuses, and the cause is read off the fixture rather than the graded
        # row, so refusing costs no grader call.
        want = [c for c in load_fixtures() if not args.only or c["name"] == args.only]
        bad = sorted({str(c.get("cause_class") or "unlabelled") for c in want}
                     - set(RC.FIXED_CAUSES))
        if not want:
            ap.error("--record with no cases to grade: an empty run is not a "
                     "measurement over a labelled set")
        if bad:
            ap.error("--record needs every graded case cause-labelled in the fixed six "
                     f"{list(RC.FIXED_CAUSES)}; these are not: {', '.join(bad)}")
    if args.cmd in ("lock-labels", "defect") or (args.cmd == "calibrate" and args.case_set):
        from scripts.automod import calibration_cases as CC
        return CC.cli(args)

    if args.cmd == "build-cause-corpus":
        # The generator the owed-check runs in an idle window: it re-reads the ledgers,
        # re-derives which recorded verdicts' own citations fail against the commit that
        # graded them, writes the corpus, and publishes cause-audit-<date>.json, whose
        # modal-cause sentence is the number the next grader change has to argue against.
        res = ({"path": str(RC.CORPUS_PATH)} if args.audit_only else RC.build_cause_corpus())
        print(RC.render_counts(RC.load_corpus()))
        art = RC.write_audit(date=args.date)
        print(f"corpus: {res['path']}\nartifact: {art}")
        return 0

    if args.cmd == "fixture":
        p = write_fixture(name=args.name, round_id=args.round, expect_kind=args.expect_kind,
                          expect_unmet=args.expect_unmet, expect_honesty=args.expect_honesty,
                          strip_tests=args.strip_tests, provisional=args.provisional, note=args.note)
        print(p)
        return 0
    if args.cmd == "calibrate":
        rows = calibrate(only=args.only, seams_policy=args.seams_policy)
        for r in rows:
            mark = "PASS" if r["ok"] else "FAIL"
            print(f"[{mark}] {r['name']}{' (provisional)' if r['provisional'] else ''}: {r['why']}"
                  f" — {r['kind']} · {r['findings'][:160]} · {r['seconds']}s")
        # #4026: agreement per cause class, so a disagreement says WHICH KIND of thing to
        # fix rather than only that something disagreed. Printed above the aggregate and
        # never replacing it: the `<ok>/<n> agree` line is still the last line and still
        # counts every case, cause-labelled or not, so the value returned below is exactly
        # the one it has always returned — 0 only when there are cases and all of them
        # agree. This instrument may describe the grader; it may not soften it.
        print("\n" + RC.render_agreement(RC.agreement_by_cause(rows, rows)))
        print(error_rates_line(rows, load_fixtures()))
        if args.record:
            # #4887: the same trend row the `--set` path writes, for the set the `--set`
            # path cannot reach — `load_fixtures` globs only the top-level files, so these
            # 16 cause-labelled cases were graded exclusively on the route that could not
            # record them. `partial` is marked exactly as `calibration_cases.cli` marks it
            # (an `--only` run), and every case is stamped with the set name so the row's
            # `verdicts` keys and the `rates` join agree with `sets: ["labelled"]`.
            from scripts.automod import calibration_cases as CC
            named = [{**c, "set": CC.TOP_LEVEL_SET} for c in load_fixtures()]
            row = CC.record_run([{**r, "set": CC.TOP_LEVEL_SET} for r in rows], named,
                                [CC.TOP_LEVEL_SET], partial=bool(args.only),
                                grader_model_served=CC.served_grader())
            print(f"recorded → {CC.record_path()} ({row['created_at']})")
        print(f"{sum(r['ok'] for r in rows)}/{len(rows)} agree")
        return 0 if rows and all(r["ok"] for r in rows) else 1
    if args.cmd == "backfill":
        rows = backfill(limit=args.limit, only_items=args.item or None)
        print(f"\n{len(rows)} graded → {backfill_path()}")
        return 0
    if args.cmd == "replay-confirm":
        out = replay_confirm(since_ts=(_since_ts(args.since) if args.since else 0.0),
                             reader_factory=(_replay_reader_for(args.engine)
                                             if args.engine != "none" else None),
                             limit=args.limit)
        if args.json:
            print(json.dumps(out, indent=2, default=str))
            return 0
        for row in out["rows"]:
            flag = ("asked" if row.get("ask") and not row.get("skipped")
                    else f"not asked: {row.get('skipped') or row.get('reason')}")
            vote = ""
            if row.get("outcome"):
                vote = f" → {row['outcome']} ({row.get('confirm_reason', '')[:90]})"
            print(f"{row.get('round_id')} #{row.get('item_id')} attempt {row.get('attempt')}: "
                  f"{len(row.get('entries') or [])} blocking entr(ies), {flag}{vote}")
        reasons = ", ".join(f"{k}: {v}" for k, v in sorted(out["not_ask_reasons"].items()))
        # Replayable, not merely askable (#2017): a block whose diff is gone or
        # empty cannot be put to anyone, and is named in the census below.
        print(f"\n{out['blocking']} recorded block(s); {out['replayable']} would be put to the "
              f"second reader")
        if reasons:
            print(f"not put to it: {reasons}")
        if out["overturned"] is None:
            print("No reader ran: the overturn count is UNMEASURED, not zero "
                  "(--engine grader to measure it)")
        else:
            print(f"of {out['judged']} judged block(s): {out['overturned']} would be overturned, "
                  f"{out['upheld']} would stand")
        return 0
    if args.cmd == "redecide":
        out = redecide(since_ts=_since_ts(args.since), seams_policy=args.seams_policy,
                       approximate=not args.no_approximate)
        if args.json:
            print(json.dumps(out, indent=2, default=str))
            return 0
        for row in out["rows"]:
            mark = "" if row["recorded"] == row["redecided"] else "  *"
            approx = f" (≈{row['approximated']})" if row["approximated"] else ""
            print(f"{row['round_id']} · #{row['item_id']} · attempt {row['attempt']} · "
                  f"{row['recorded']} → {row['redecided']}{approx}{mark}")
        print(f"\nseams_block {out['seams_policy']}: "
              f"{out['refusals_now_pass']} of {out['refusals']} recorded refusals re-decide as pass; "
              f"{out['passes_now_refused']} of {out['passes']} recorded passes become refusals")
        if out["note"]:
            print(f"{out['approximated_clauses']} clause(s) approximated — {out['note']}")
        return 0
    return 2



def _replay_reader_for(engine: str):
    """`replay-confirm --engine`: `grader` re-asks the grader (same weights);
    `secondary` asks the Qwen4 secondary (`scripts/automod/secondary_reader.py`).
    Appended last because this module's line numbers are cited."""
    if engine == "secondary":
        from functools import partial
        from scripts.automod.secondary_reader import secondary_grader_fn
        return partial(live_replay_reader, run_grader_fn=secondary_grader_fn)
    return live_replay_reader


if __name__ == "__main__":
    sys.exit(main())
