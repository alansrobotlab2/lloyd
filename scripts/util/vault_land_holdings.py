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
  * **stderr** — one `vault-commit.sh: LEFT DIRTY <path> — …` line per held path,
    naming the owning item or session, at column 0 for the reason
    `sqlite_sidecar_findings.refusal_line` gives: an indented line would be scored as
    an `unattributed dirty state:` path entry by the reader at the other end. The line
    says the bytes are untouched, because "left out of this commit" must never read as
    "deleted".
  * exit 0 — it answered, whatever the answer was. Non-zero means it could not answer,
    and the wrapper then commits everything as it did before this rung existed: a
    snapshot door that fails closed would strand every nightly writer's state because
    one state dir was unreadable, which is #2245's ~20 minutes again.

## Not taken, deliberately

The skip is at the `git add` step, and only in the no-pathspec mode. A path another
writer had ALREADY staged is in the index, and unstaging it would reach into that
writer's index — `land()` stages at its own `git add` and commits minutes later with a
plain `git commit` that commits the index, so a `git reset` here would hand it a commit
missing its own paths and a ledger row saying the opposite. And a caller that passed
`-- <paths>` has claimed those paths as its own work, which is a different claim from
the sweep's silent one; whether that door should consult markers too is the ruling
#5202 leaves owed, not a change to make underneath it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.data_root import vault_root  # noqa: E402  — the vault root, both override names
from scripts.automod import state as S  # noqa: E402  — liveness lives there, see the rule


def _entry_matches(entry: str, path: str, vault: Path) -> bool:
    """Does a marker entry name `path`, or the directory holding it?

    Exact, or under it with the slash boundary — the wrapper's `owns_one_of` rule, so
    the two ownership readings in this script cannot disagree about what `mem` covers.
    """
    entry = entry.strip()
    if not entry:
        return False
    root = f"{vault.resolve()}/"
    if entry.startswith(root):
        entry = entry[len(root):]
    while entry.startswith("./"):
        entry = entry[2:]
    entry = entry.lstrip("/").rstrip("/")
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


def held_paths(candidates: list[str], vault: Path,
               markers: list[dict] | None = None) -> list[tuple[str, str]]:
    """(path, owner) for every candidate a LIVE land names, candidates in order.

    `markers` is a seam for tests and for a caller that already paid for the liveness
    reads; by default they come from `S.live_vault_land_markers()`, which is the whole
    point of the module and so is never defaulted away.
    """
    if markers is None:
        markers = S.live_vault_land_markers()
    named = [([str(p) for p in rec.get("paths") or []], owner_label(rec))
             for rec in markers]
    out: list[tuple[str, str]] = []
    for path in candidates:
        owners = [label for paths, label in named
                  if any(_entry_matches(e, path, vault) for e in paths)]
        if owners:
            out.append((path, "; ".join(owners)))
    return out


def report_line(path: str, owner: str) -> str:
    """The stderr line for one held path: column 0, the path, the owner, and the fact
    that the file is untouched on disk."""
    return (f"vault-commit.sh: LEFT DIRTY {path} — held by a vault land in flight for "
            f"{owner}; not staged, so it stays dirty for that land (its bytes on disk "
            f"are untouched) (#5202)")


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
    args = ap.parse_args(argv)

    vault = Path(args.vault) if args.vault else vault_root()
    for path, owner in held_paths(_candidates(args), vault):
        print(report_line(path, owner), file=sys.stderr, flush=True)
        print(path, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
