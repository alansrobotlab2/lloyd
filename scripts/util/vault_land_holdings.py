#!/usr/bin/env python3
"""Name the dirty paths a vault land in flight owns, so a commit leaves them alone.

`scripts/util/vault-commit.sh` invoked with no pathspec stages EVERY dirty path in
`~/obsidian`. That is the mode all three snapshot producers use — `skills-mgmt:
pre-run snapshot (unattributed dirty state)`, `autonomy-data-pipeline: pre-flight …`,
`nightly-reflection: pre-flight …` — and a `pre-flight`/`pre-run` step runs before its
job writes anything, so everything it takes is somebody else's. One of those somebodies
is now measurable: `automod_vault_land`, which writes its vault files, then spends
minutes in validation, the second reader's review and the code-agreement probe, and
only then stages and commits. A snapshot landing inside that window commits the land's
paths under the snapshot's subject, and the land's own commit step —
`scripts/automod/vault_round.py::land`, which has its own `git add` and `git commit`
and never calls the wrapper — is left with a clean worktree for those paths and
correctly refuses itself.

That is vault `6a167ad2d` (2026-12-14 11:07:16Z): item 5199's land started 10:50:37Z,
its review passed all five clauses at 10:53:22Z, the snapshot committed
`skills/nightly-reflection-signals/SKILL.md` and its `probes-archive.md` at 11:07:16Z,
and at 11:09:40Z the land ledgered `ok: false` reading "nothing to commit on those
paths", naming `6a167ad2d` as the holder. The same commit also took two paths named by
another live marker (`lloyd/memory/memory-md-ledger.md` and
`lloyd/memory/uncommitted-worktree-edits-are-git-discardable.md`), so one sweep
stranded two lands. It is not a one-off: 35 `vault_land ok:false` rows contain that
sentence since 2026-11-30, and 39 of the 58 path entries in their `held_by` maps name
a commit whose subject carries `(unattributed dirty state)`.

What the content costs is authorship, not durability — `held_by_head_landing` rescues a
swept land whose `vault_review` row passed, which is how #5199 closed — so this is sold
on two things: `git blame` naming the writing item instead of the committing job, and
removing a refusal row that states a remedy ("read that sha's body") nobody can act on.

## The rule

A path is HELD when a marker under `<state>/vault_lands/*.json` names it and that
marker's land is live. Liveness is `scripts.automod.state.live_vault_land_markers`,
which is `_vault_land_marker_live` over every marker — pid alive AND the process not
started after the marker's stamp. Nothing is reimplemented here, and that is the
clause: the same marker has to answer the same way to the land's retry refusal
(`vault_land_in_progress`), or the sweep commits exactly the content the refusal is
protecting. Keying on the pid's start time is what keeps a recycled pid from owning
`lloyd/MEMORY.md` forever, and keying on liveness rather than existence is what keeps
the nightly snapshot from freezing on the stale markers that are the common case — 5 of
5 markers on disk at triage were dead, the oldest ~15 days.

Matching is exact, or the dirty path sitting UNDER a named entry (so a marker naming
`skills/foo/` holds `skills/foo/SKILL.md`), with the same slash rule as the wrapper's
`owns_one_of`: `mem` must not claim `memory/x.md`. A leading `./`, a leading `/` or the
vault root itself are stripped from an entry first, because the marker records the
caller's raw `paths` argument and `land()` normalises separately.

## Interface

    vault_land_holdings.py [--vault PATH] [--paths-stdin | --paths-file F | --path P]…
                           [--index | --scoped]

  * `--vault` names the vault root, for the one thing it needs it for: stripping an
    entry a marker recorded absolutely as `<vault>/memory/x.md`. Its default is the
    repo's own resolver, `app.data_root.vault_root`, which reads BOTH override names
    (`LLOYD_VAULT_ROOT` then `LLOYD_VAULT`) — `tests/test_no_runtime_paths_in_code.py`
    is the rail that says a module may not join `obsidian` to a home directory unless
    it honours both, because a caller that sandboxed itself with the name the reader
    ignores would be answered about the live vault. The wrapper always passes
    `--vault "$VAULT"`, so this default is the hand-run case.
  * stdin / file / repeated `--path` name the candidate paths — the dirty set the
    wrapper is about to stage, vault-relative, one per line. A path is only ever held
    if it is a candidate, so a marker naming a clean path says nothing.
  * **stdout** — one held path per line, for the wrapper to pull out of its `CHANGED`
    array. One path per line is how every sibling rung here returns refusals
    (`skill_timezone_findings.py`, `ledger_strand_findings.py`); a path containing a
    newline is not representable through this door, or through those.
  * **stderr** — one `vault-commit.sh: LEFT DIRTY <path> — …` line per held path (headed
    `SCOPED SKIP` when `--scoped` is given, see below),
    naming the owning item or session, at column 0 for the reason
    `sqlite_sidecar_findings.refusal_line` gives: an indented line would be scored as
    an `unattributed dirty state:` path entry by the reader at the other end. The line
    says the bytes are untouched, because "left out of this commit" must never read as
    "deleted".
  * `--index` switches the arm, not the source: a candidate counts only if the index ALSO
    holds it (`index_paths` reads that itself, at answer time), and a hit is reported with
    `refusal_line` — the `IN THIS COMMIT'S INDEX` sentence — instead of `report_line`'s
    `LEFT DIRTY …` one, because the truth about that path is the opposite. Given `--index`
    with NO candidate list, the index is the candidate list: that is how the wrapper asks
    (#5230), so no caller has to read the index to ask the question and this module stays
    the only reader of it in the lane. The wrapper asks the SAME question in both modes
    (#5231): with no pathspec any answer at all refuses the whole commit, and in
    `-- <paths>` mode the call is refused only when a held path falls under one of the
    caller's own paths — the scope test is the wrapper's `owns_one_of`, see "Taken by
    #5231" below. Each arm carries its OWN countable token on the wrapper's run line
    (`STAGED BY A LIVE LAND` for the sweep, `PATHSPEC COMMIT REFUSED` for the scoped
    door), one per refusal whatever the paths, so the two doors' collision rates can be
    counted apart instead of collapsing into one number.
  * `--scoped` changes ONLY the token on the skip line, and is what the pathspec door's
    SKIP arm (#5267) passes: the same candidates, the same answer, the same
    `not staged, so it stays dirty for that land` sentence, headed `SCOPED SKIP` instead
    of `LEFT DIRTY`. The wrapper has one arm per door so the 2026-12-23 recheck can count
    a scoped drop apart from a sweep drop, and a line re-worded by the caller would put
    that sentence under two authors. Mutually exclusive with `--index`, because the two
    pick which sentence a hit earns and no run has two answers.
  * exit 0 — it answered, whatever the answer was. Non-zero means it could not answer,
    and the wrapper then commits everything as it did before this rung existed: a
    snapshot door that fails closed would strand every nightly writer's state because
    one state dir was unreadable, which is #2245's ~20 minutes again.

## Not taken, deliberately

Two things are still not taken, and one thing is stated wrongly by the paragraph this
one replaces, so read it as amended rather than as #5202's text.

**Not taken: unstaging.** The skip arm stays at the `git add` step. A path another
writer had already put in the index is NOT taken out of it: `git reset`/`restore
--staged` on somebody else's index entry would reach into their write and hand `land()`
— which stages at its own `git add` and commits minutes later with a plain `git commit`
over the index — a commit of its paths minus one and a ledger row saying the opposite.
That false green is worse than the false refusal #5230 now makes, and the ruling that
chose the refusal is recorded on that item, not re-litigated here. What #5230 changed is
the OTHER half of what #5202's paragraph implied: the whole no-pathspec commit is now
REFUSED while a live land owns anything the index holds, so the land's path is neither
committed by the snapshot nor pulled out from under it.

**Taken by #5231: the pathspec arm, scoped by the caller's own paths.** A caller that
passed `-- <paths>` has claimed those paths as its own work — which is exactly why the
door used to consult nothing, and why consulting everything would have been wrong: the
ruling landed is that the index arm now runs in BOTH modes, and in pathspec mode it
refuses only when a held path falls under one of the caller's pathspecs. The scope test
is the wrapper's `owns_one_of` (this module's `_entry_matches` is the same rule for the
marker side), applied to this rung's answer, so the one thing the scoped door adds is
which of the held paths it is on the hook for. Measured by door over the ledger before
the change: of the 611 `held_by` path entries under the 335 "nothing to commit on those
paths" rows, 55 (over 30 holder shas, newest 2026-12-12) name a commit whose body carries
the DECLARED-ownership sentence — and `OWNERSHIP=declared` is reachable only with a
non-empty pathspec, so all 55 were losses through THIS door, from callers that pass whole
directories (`-- autonomy/ memory/ skills/ backlog/ …`).

What is still NOT taken: a held path that falls outside EVERY pathspec the caller named.
The wrapper's `git commit` takes the whole index, so such a path rides in anyway; whether
that residual should be cleared by the #4382 scratch-index route (which resets a COPY of
the index, so it does not breach #5230's no-`git reset` ruling) is owed to owed-check, and
the wrapper's clause-2 test pins today's behaviour as unchanged until it is ruled.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from functools import partial
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.data_root import vault_root  # noqa: E402  — the vault root, both override names
from scripts.automod import state as S  # noqa: E402  — liveness lives there, see the rule


def _stripped(path: str, vault: Path) -> str:
    """A path in the one spelling this module compares on: vault root, `./` and any
    leading `/` off, trailing `/` off, whitespace off.

    One helper because two readers need the same reading. A marker entry is the
    caller's raw `paths` argument — which `land()` normalises separately, so it can
    arrive absolute, `./`-prefixed or as the vault root itself — and a candidate comes
    from `git status` or `git diff --cached`, which are always vault-relative. The
    index arm of #5230 compares an index path against a candidate, and a comparison
    where only one side has its prefix stripped is a comparison that quietly never
    matches, which in this module's case means a false "nothing held" answer.
    """
    path = path.strip()
    root = f"{vault.resolve()}/"
    if path.startswith(root):
        path = path[len(root):]
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/").rstrip("/")


def _entry_matches(entry: str, path: str, vault: Path) -> bool:
    """Does a marker entry name `path`, or the directory holding it?

    Exact, or under it with the slash boundary — the wrapper's `owns_one_of` rule, so
    the two ownership readings in this script cannot disagree about what `mem` covers.
    """
    entry = _stripped(entry, vault)
    if not entry:
        return False
    return path == entry or path.startswith(entry + "/")


def owner_label(rec: dict) -> str:
    """Who owns a marker: `item <id>`, or `session <sid>` for an item-less land.

    Both arms are real. `automod_vault_land` keys its marker by item when it has one
    and by session when it does not — which is most prose lands — and a report that
    printed `item None` for the second kind sends its reader looking for an item that
    does not exist.
    """
    item_id = rec.get("item_id")
    who = (f"item {item_id}" if item_id not in (None, "")
           else f"session {rec.get('session_id') or 'unknown'}")
    bits = [str(rec.get("pid") or "?"), f"started {rec.get('started_iso') or '?'}"]
    return f"{who} (pid {', '.join(bits)})"


def index_paths(vault: Path) -> list[str]:
    """Paths the INDEX holds right now — the same read the wrapper makes at its own
    #1070 disclosure (`git diff --cached --name-only -z`).

    Empty on any failure, and that is the right answer here: an index this rung cannot
    read must not be reported as holding a land's path, because holding is the answer
    that REFUSES a commit. A door that cannot read fails open, which is the same rule
    the wrapper applies to this rung's exit code.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(vault), "diff", "--cached", "--name-only", "-z"],
            capture_output=True, text=True, timeout=60)
    except Exception:      # noqa: BLE001 — no answer is the fail-open answer
        return []
    if proc.returncode != 0:
        return []
    return [p for p in proc.stdout.split("\0") if p]


def held_paths(candidates: list[str], vault: Path,
               markers: list[dict] | None = None,
               restrict_to: list[str] | None = None) -> list[tuple[str, str]]:
    """(path, owner) for every candidate a LIVE land names, candidates in order.

    `markers` is a seam for tests and for a caller that already paid for the liveness
    reads; by default they come from `S.live_vault_land_markers()`, which is the whole
    point of the module and so is never defaulted away.

    `restrict_to` is the index's own list (`index_paths`). When it is given, a candidate
    counts only if the index holds it too — #5230's question, "which of the paths THIS
    commit is about to carry does a live land own". The rung reads the index itself
    rather than trusting a list the caller read earlier: the wrapper's own `CHANGED`
    read happens hundreds of lines before its `git commit`, which is exactly the gap
    that made #5202's report line false about a staged path. Comparing here, at answer
    time, is what makes the answer true of the index the commit will take.
    """
    if markers is None:
        markers = S.live_vault_land_markers()
    if restrict_to is not None:
        held = {_stripped(p, vault) for p in restrict_to}
        candidates = [c for c in candidates if _stripped(c, vault) in held]
    named = [([str(p) for p in rec.get("paths") or []], owner_label(rec))
             for rec in markers]
    out: list[tuple[str, str]] = []
    for path in candidates:
        owners = [label for paths, label in named
                  if any(_entry_matches(e, path, vault) for e in paths)]
        if owners:
            out.append((path, "; ".join(owners)))
    return out


#: The token at the head of the no-pathspec sweep's per-path skip line (#5202). It is a
#: constant rather than prose inside the f-string because the 2026-12-23 recheck of
#: #5230/#5231 counts it: one line per path this wrapper declined to `git add`.
SKIP_TOKEN = "LEFT DIRTY"

#: #5267: the same sentence's head through the SCOPED door, so the two doors' drop rates
#: are countable apart. Chosen so that neither this string nor ``SKIP_TOKEN`` is a
#: substring of the other, of ``IN THIS COMMIT'S INDEX``, or of either run-line token
#: (`STAGED BY A LIVE LAND`, `PATHSPEC COMMIT REFUSED`): a grep that folded one arm into
#: another's count would answer a question nobody asked.
SCOPED_SKIP_TOKEN = "SCOPED SKIP"


def report_line(path: str, owner: str, *, scoped: bool = False) -> str:
    """The stderr line for one held path: column 0, the path, the owner, and the fact
    that the file is untouched on disk.

    The sentence's middle clause is a claim about the INDEX, not a figure of speech —
    it is true only of a path this sweep is declining to `git add`. A path another
    writer had already staged is the opposite case and must get `refusal_line`
    instead (#5230; #5202 had no other line to give it, and so told the land its path
    was left dirty in the same run that committed it).

    `scoped=True` (#5267) is the same claim made from the other door, so it changes the
    head and the trailing citation and nothing else: the wrapper's pathspec arm asks
    about paths whose dirt the INDEX does not hold yet, which is exactly the state this
    sentence describes, so the one difference a reader needs is which arm said it.
    """
    token, item = (SCOPED_SKIP_TOKEN, "#5267") if scoped else (SKIP_TOKEN, "#5202")
    return (f"vault-commit.sh: {token} {path} — held by a vault land in flight for "
            f"{owner}; not staged, so it stays dirty for that land (its bytes on disk "
            f"are untouched) ({item})")


def refusal_line(path: str, owner: str) -> str:
    """The stderr line for one path the index already holds that a LIVE land owns.

    Same shape as `report_line` -- column 0, the path, the owner, what will be done about
    it -- with the middle clause reversed, because the state is the opposite: the sweep
    is not declining to stage the file, it is declining to COMMIT a file another writer
    had already staged, and it is doing so for the whole commit.

    It carries NO token, and that is a measurement decision rather than a taste. The
    owed-check counts the wrapper's `STAGED BY A LIVE LAND` run line against
    `vault_land ok:false` "nothing to commit on those paths" rows to tell a sub-second
    staging collision from a stall that is freezing snapshots, so ONE token per REFUSAL
    is what makes that count a count of events: a land holding three paths is one
    collision, and a token on each path line would triple the very rate being judged.
    The token is also deliberately not a substring of the `LEFT DIRTY` sentence above —
    the two arms report different actions on different sets of paths, and a count that
    silently includes both answers a question nobody asked.
    """
    return (f"vault-commit.sh: IN THIS COMMIT'S INDEX {path} -- belongs to the vault "
            f"land in flight for {owner}; it stays staged and untouched, and this "
            f"commit is refused outright: nothing is committed and nothing is "
            f"unstaged, because an entry this writer did not stage is not its to take, "
            f"and resetting it would hand the land a commit of its own paths minus one "
            f"(#5230, the window #5202 named and left open; #5231 takes the same answer "
            f"through the scoped door when the path falls under one the caller named)")


def _candidates(args: argparse.Namespace) -> list[str]:
    raw = ""
    if args.paths_stdin:
        raw = sys.stdin.read()
    elif args.paths_file:
        raw = Path(args.paths_file).read_text(encoding="utf-8", errors="replace")
    else:
        raw = "\n".join(args.path or [])
    return [line for line in (ln.strip() for ln in raw.splitlines()) if line]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--vault", default=None,
                    help="vault root, to strip an absolute marker entry "
                         "(default: the repo's resolver, app.data_root.vault_root)")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--path", action="append",
                     help="a candidate dirty path; repeatable")
    src.add_argument("--paths-file", help="file of candidate paths, one per line")
    src.add_argument("--paths-stdin", action="store_true",
                     help="read candidate paths, one per line, from stdin")
    ap.add_argument("--index", action="store_true",
                    help="keep only candidates the index currently holds, and report a "
                         "hit as a REFUSED COMMIT rather than as a path left out "
                         "(#5230: the no-pathspec snapshot arm)")
    ap.add_argument("--scoped", action="store_true",
                    help="report a hit with the same skip sentence headed "
                         "`SCOPED SKIP` (#5267: the pathspec door's skip arm), so the "
                         "two doors' drop counts stay separable")
    args = ap.parse_args(argv)
    if args.scoped and args.index:
        # Not an argparse mutually-exclusive group, because `--index` was a plain flag
        # before #5267 and every existing caller and test passes it that way. The two
        # choose which sentence a hit earns, so a run that asks for both has no answer
        # to print: refuse the invocation instead of picking one and quietly moving the
        # other token's count.
        ap.error("--index and --scoped choose different report lines; pass one")

    vault = Path(args.vault) if args.vault else vault_root()
    # Which line a hit earns is the two arms' whole difference: an answer about paths the
    # sweep will decline to stage, an answer about those same paths made from the scoped
    # door (#5267, same sentence under its own token), and an answer about paths the
    # commit is already carrying. `held_paths` stays the single liveness rule for all
    # three, and the stdout contract — one held path per line — is identical.
    if args.index:
        line = refusal_line
    elif args.scoped:
        line = partial(report_line, scoped=True)
    else:
        line = report_line
    index = index_paths(vault) if args.index else None
    candidates = _candidates(args)
    if args.index and not candidates:
        # `--index` with no candidate list is the wrapper's question: "what does the index
        # hold that a land owns?" The index is then BOTH sides of the intersection, so the
        # caller never has to read the index to ask — which is what keeps this module the
        # only place in the lane that measures it.
        candidates = list(index or [])
    for path, owner in held_paths(candidates, vault, restrict_to=index):
        print(line(path, owner), file=sys.stderr, flush=True)
        print(path, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
