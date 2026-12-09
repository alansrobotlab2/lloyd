#!/usr/bin/env python3
"""Refuse a commit whose OWN added lines put a bare `path.py:<line>` cite into a served SKILL.md.

The rule is `scripts/skill_lint.py::check_line_cites` — one definition, and this module
adds no matcher of its own to it. What this module owns is the question the definition
cannot ask: **did THIS commit write that cite?**

Three readers of that one definition existed before this file, and none of them stood on
the nightly writer's path. `scripts/automod/vault_round.py::skill_line_cite_errors`
(#4806) refuses at `automod_vault_land`, reading the working tree of a path list a round
hands it; `tests/test_skill_lint_gates.py` reports over the live corpus; `skill_lint`'s
own advisory scan counts. The lane that actually writes served skills at night — the
nightly Knowledge Write job, whose runbook says to commit `… skills/ …` through
`scripts/util/vault-commit.sh` — went through a wrapper with eight checks and no cite
check among them: at the base of #4913 `grep -in cite` over that 906-line script returned
nothing, and `git grep -n check_line_cites` reached the ban from exactly one commit door,
`vault_round.py`'s. A guard on one of two write surfaces is not a guard (#2468), and this
is the surface a nightly prose edit crosses.

It has bitten repeatedly. Vault `7e0498a2e` (2026-12-03) reddened `main` hours after a
nightly write (#4805); vault `281f96324` ("nightly: knowledge write 2026-12-06") put a
line cite for `app/autonomy.py` back into a skill three days after #4858 had moved that
skill's cites out (#4911, repaired by vault `abbc58b06`), reddening four nodes in
`tests/test_skill_lint_gates.py` at `main`, which the gate's `base_probe` files as
not-the-round's and passes every later promotion over the red tree. And
`a9d39fad4` (2026-12-08) added one more cite that survives only because the carry table
already names it — the exemption map, not any door, is what keeps the corpus green.

Why diff-relative, and why that is the only shape this door can take: the carry table
`LINE_CITE_EXEMPT` is CODE, so a nightly lane that loses a cite has no edit it is allowed
to make in answer, and a whole-body check over touched files would park a red on prose no
round controls — the standing objection at `vault_round.py`'s own scope note. So only
cites whose span sits inside a `+` range of this commit's staged diff are judged: a
grandfathered carry, a moved block, or a re-stage of an untouched skill commits, and the
refused line is one the author can re-point to `path.py::symbol`, which is exactly what
#4911's repair did. Same reasoning as the sibling `skill_timezone_findings.py`, which
solved this class one step earlier and is the shape copied here line for line.

Scope is exactly what the matcher can judge and exactly what the land rail judges:
`skills/<slug>/SKILL.md`, two slashes, nothing deeper. A skill's sibling `.md` is NOT
refused here — #4776's owed-check keeps the graded ban `.py`-only, and #4718's closed
ledger rules against widening it to sibling files, which are dated-witness archives whose
figures must be carried and re-dated rather than re-pointed. If a rail for those is ever
added, it warns; it does not refuse.

How "this commit wrote that cite" is measured, and why each step is git's answer and not
mine (the three mechanics are the sibling module's, verbatim):

  * the file set and its status come from ``git diff --cached --name-status -z -M --
    skills/`` — NUL-separated so a path with a space or a quote cannot be read as two
    records;
  * the line numbers come from ``git diff --cached -U0 -M`` hunk headers, taking the NEW
    file's side: with zero context lines every line inside a ``+`` range is a line this
    commit wrote. Both pathspecs of a rename are passed, because naming only the
    destination makes git answer "new file, every line added" and a ``git mv`` of a file
    that already carried a carry would then be refused for content nobody typed;
  * the CONTENT comes from ``git show :<path>``, the index copy, never the working tree:
    this wrapper commits pathspec-scoped batches (#1867, #2245), so a fix that is
    dirty-but-unstaged is not in the commit, and reading the tree would let the rung bless
    a commit that still ships the cite it just inspected.

The line-number problem has one wrinkle the clock rail does not have, and it is the whole
reason this module maps spans instead of asking the rule one line at a time.
``check_line_cites`` is handed ONE FILE'S CONTENT and returns the banned cites, because
its matcher deliberately matches a cite broken across a newline (``foo.py:`` + newline +
``1234`` is the same offence, which is why the keys are whitespace-stripped). A
line-at-a-time reader finds none of those, which is the shape that missed the cites #4718
was filed from. So this module runs the rule's OWN compiled pattern over the whole staged
blob to get each cite's span, intersects that span with git's added-line set, and asks
``check_line_cites`` which of the cites in the file are offences. Position mapping here,
guilt there, and an equality check against `_line_cites` that raises rather than reporting
a clean tree if the two ever disagree about the corpus.

Exit codes are the family's, and the polarity is the reason they matter: 0 when no cite
this commit wrote is an offence, exactly 1 when at least one is (a counting exit would
read as a broken check to the bash door), and 3 when the check could not look at all.
Anything this module cannot decide raises :class:`CiteCheckUnavailable` and becomes a 3 —
never a 0, which is a clean read, and never a 1, which from a crash would refuse every
vault commit in the tree while naming no path.

Usage::

    skill_line_cite_findings.py [--vault DIR] [--json] [--commit REV]

On a refusal, stdout carries the refused paths, one per line and nothing else, which is
what ``vault-commit.sh`` pulls out of the index; the refusal prose is all on stderr.
``--commit REV`` judges one historical commit (its first parent, or the empty tree for a
root) instead of the index, which is what lets the acceptance replay run the live rail
over real vault history instead of over a paraphrase of it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# Started BY PATH by the commit hook, which puts `scripts/util/` on `sys.path[0]` and
# not the checkout (#3403). Nothing at checkout-root scope is imported at module level:
# a top-level `ModuleNotFoundError` here would exit 1, and 1 is this tool's REFUSAL
# code, so a broken import would refuse every vault commit while naming no path. The
# rule is loaded lazily inside the guarded call instead, so the same failure is a 3.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: The governed tree, vault-relative, and the served file inside it. Two slashes and the
#: exact leaf name — the land rail's selector (`skill_line_cite_errors`) and this are the
#: same set on purpose, so a clean scan at one door means what it means at the other, and
#: a sibling `SKILL.md`-shaped file three directories down is judged by neither.
SKILLS_DIR = "skills"
SKILL_LEAF = "SKILL.md"

#: Where the one definition lives. Loaded by path, not by package name: this module is
#: started from `scripts/util/` by a bash door that has no interpreter to share, and a
#: namespace-package lookup would be a second way for the same file to fail to load.
_RULE_PATH = _REPO_ROOT / "scripts" / "skill_lint.py"

#: `@@ -a,b +c,d @@`, the hunk header of `git diff -U0`. `b` and `d` are omitted when
#: the count is 1 (`@@ -2 +2 @@`), and `d` is `0` for a pure deletion, which is why the
#: capture groups are optional and the range is built from the NEW side only.
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)

#: Git's empty tree, the parent of a root commit. Naming it beats special-casing an
#: unborn HEAD: `git diff <empty-tree> <rev>` answers every line as added, which is the
#: honest answer about a commit that really does write every line in it.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class CiteCheckUnavailable(Exception):
    """The instrument could not run — exit 3, never a clean 0 and never a refusal."""


def served_skill_slug(path: str) -> str | None:
    """The slug for a served `skills/<slug>/SKILL.md`, else None.

    The same three conditions the land rail applies (`startswith("skills/")`,
    `endswith("/SKILL.md")`, exactly two slashes), and the slug is the middle component
    because `check_line_cites` keys its exemptions per skill, not per path.
    """
    if not (path.startswith(SKILLS_DIR + "/") and path.endswith("/" + SKILL_LEAF)):
        return None
    if path.count("/") != 2:
        return None
    return path.split("/")[1]


def _git(vault: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(vault), *args],
                          capture_output=True, text=True)


def _git_bytes(vault: Path, *args: str) -> subprocess.CompletedProcess:
    """A blob read in bytes. `text=True` would translate CRLF to LF and move every
    line number below the point of the first CRLF, so line N would name a different
    line than the one `git diff` reported."""
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True)


#: One loaded rule per process. A replay over a window of vault history asks the same
#: question of a dozen commits, and `skill_lint` pulls in `app.prompt_builder` on import:
#: re-executing that module per commit would make the rail too slow to sit on a commit
#: path. Only a SUCCESSFUL load is cached, so a rule that cannot load is retried and
#: reported on every call rather than remembered as broken.
_RULE_CACHE: dict[str, object] = {}


def _load_rule():
    """`scripts/skill_lint.py`, the one definition of the ban.

    By path rather than `from scripts import skill_lint`, for the reason in the header:
    this file runs under an interpreter that was started with `scripts/util/` on its
    path. `skill_lint` inserts the checkout itself for its own imports, and a failure
    inside it — a missing `pyyaml`, say, whose absence it answers by exiting 2 — becomes
    a 3 here rather than a verdict.
    """
    import importlib.util

    key = str(_RULE_PATH)
    cached = _RULE_CACHE.get(key)
    if cached is not None:
        return cached
    if not _RULE_PATH.exists():
        raise CiteCheckUnavailable(f"no rule module at {_RULE_PATH}")
    spec = importlib.util.spec_from_file_location("skill_lint_for_cite_rung",
                                                 _RULE_PATH)
    if spec is None or spec.loader is None:
        raise CiteCheckUnavailable(f"cannot load {_RULE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — reported, never laundered
        # `SystemExit` is in the tuple because `skill_lint` calls `sys.exit(2)` when
        # `yaml` is missing. Left alone it would end the process with a bare traceback
        # whose code the bash door cannot distinguish from argparse's usage error.
        raise CiteCheckUnavailable(
            f"{_RULE_PATH.name}: {type(exc).__name__}: {exc}") from exc
    for needed in ("check_line_cites", "_line_cites", "LINE_CITE_RE"):
        if not hasattr(mod, needed):
            raise CiteCheckUnavailable(f"{_RULE_PATH.name} has no {needed}")
    _RULE_CACHE[key] = mod
    return mod


def _diff_range(vault: Path, commit: str | None) -> list[str]:
    """The `git diff` argument prefix for the subject of this run.

    `None` is the index (`--cached`), which is what the bash door asks for. A revision is
    judged against its FIRST parent — the nightly lane commits linearly on `main` and the
    acceptance replay reads that history, so the merge case is named rather than guessed
    at, and `git log`'s own first-parent walk is what the replay enumerates.
    """
    if commit is None:
        return ["--cached"]
    r = _git(vault, "rev-list", "--parents", "-n", "1", commit)
    if r.returncode != 0:
        raise CiteCheckUnavailable(
            f"git rev-list --parents {commit}: {(r.stderr or r.stdout).strip()[:200]}")
    parents = r.stdout.split()[1:]
    return [parents[0] if parents else _EMPTY_TREE, commit]


def _blob(vault: Path, rel: str, commit: str | None) -> str | None:
    """One path's content in the subject of this run, or None when it holds nothing.

    `:path` and not `rev=":"`, whose doubled `::path` `git show` rejects — the silent
    failure `ledger_strand_findings._blob` records: the read answers None, the caller
    reads "nothing there", and a check that never looked at a byte reports a clean tree.
    None means the path is absent from the subject, which here means a deletion, and a
    deletion adds no cite.
    """
    rev = "" if commit is None else commit
    r = _git_bytes(vault, "show", f"{rev}:{rel}")
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", "replace")


def _staged_changes(vault: Path, rng: list[str]) -> list[tuple[str, str | None, str]]:
    """`(status_letter, old_path_or_None, new_path)` for what the subject differs on.

    `-M` keeps a rename one record instead of a delete plus an all-new add
    (`_added_new_lines` takes the same flag, and the two calls have to agree about what
    one change is); `-z` keeps a path with a space in it one path; the `skills/` pathspec
    is the whole scope clause, so a commit touching nothing under it costs one git call.
    """
    r = _git(vault, "diff", *rng, "--name-status", "-z", "-M", "--", SKILLS_DIR + "/")
    if r.returncode != 0:
        raise CiteCheckUnavailable(
            f"git diff {' '.join(rng)} --name-status: "
            f"{(r.stderr or r.stdout).strip()[:200]}")
    toks = r.stdout.split("\0")
    out: list[tuple[str, str | None, str]] = []
    i = 0
    while i < len(toks):
        status = toks[i]
        i += 1
        if not status:
            break                       # the NUL that terminates the record stream
        letter = status[0]
        if letter in ("R", "C"):
            # Rename and copy records carry FROM then TO. Missing operands mean the
            # stream is not the shape documented, which is a broken read, not a 0.
            if i + 1 >= len(toks):
                raise CiteCheckUnavailable(f"truncated name-status record: {status}")
            out.append((letter, toks[i], toks[i + 1]))
            i += 2
        else:
            if i >= len(toks):
                raise CiteCheckUnavailable(f"truncated name-status record: {status}")
            out.append((letter, None, toks[i]))
            i += 1
    return out


def _added_new_lines(vault: Path, rng: list[str],
                     specs: list[str]) -> set[int]:
    """New-file line numbers this subject ADDs or MODIFIES, per git's own hunk headers.

    Both spellings of a rename are passed so git can pair them: naming only the
    destination answers `new file mode` with every line in a `+` range, which would
    refuse a `git mv` of a file that already carried a carry — the pre-image case clause
    2 exists to keep committable.
    """
    r = _git(vault, "diff", *rng, "-U0", "-M", "--", *specs)
    if r.returncode != 0:
        raise CiteCheckUnavailable(
            f"git diff {' '.join(rng)} -U0: {(r.stderr or r.stdout).strip()[:200]}")
    out: set[int] = set()
    for m in _HUNK_RE.finditer(r.stdout):
        start = int(m.group(1))
        count = int(m.group(2) or 1)
        out.update(range(start, start + count))
    return out


def _cite_spans(rule, blob: str) -> list[tuple[str, int, int]]:
    """`(cite, first_line, last_line)` for every cite in one blob, using the RULE's pattern.

    The span comes from `rule.LINE_CITE_RE` — the same compiled object the ban grades with,
    not a copy of it — because only the matcher knows where a cite is, and a wrapped
    `foo.py:` + newline + number must get the two-line span that makes it refuseable when
    either half is what this commit wrote. The whitespace-stripped key is the collapse
    `_line_cites` applies, so an exemption pins a citation and not a wrap position.
    """
    out: list[tuple[str, int, int]] = []
    for m in rule.LINE_CITE_RE.finditer(blob):
        key = "".join(m.group(0).split())
        out.append((key, blob.count("\n", 0, m.start()) + 1,
                    blob.count("\n", 0, m.end()) + 1))
    return out


def serving_changes(vault: str | Path,
                    commit: str | None = None) -> list[dict]:
    """`[{"path", "slug", "status"}, ...]` for served SKILL.md files this subject changes.

    The scope enumeration on its own, so a replay over vault history can ask "does this
    commit touch the governed shape at all" through the same selector the door uses rather
    than writing a second one. A deletion is not a serving change for this purpose: the
    subject no longer holds the file, so there is no cite in it to judge — the same
    asymmetry `fresh_line_cites` applies.
    """
    v = Path(vault)
    out: list[dict] = []
    for letter, _old, new in _staged_changes(v, _diff_range(v, commit)):
        if letter == "D":
            continue
        slug = served_skill_slug(new)
        if slug is None:
            continue
        out.append({"path": new, "slug": slug, "status": letter})
    return out


def fresh_line_cites(vault: str | Path, commit: str | None = None) -> list[dict]:
    """Offending cites on lines this subject writes. `[]` means this subject is clean.

    `[{"path", "slug", "line", "end_line", "cite", "status"}, ...]`, in path order then
    line order. `line`/`end_line` are the NEW file's numbers git counts, `status` is
    git's porcelain letter for that path (`A`/`M`/`R`/`C`/`T`), which is what makes a
    refusal's "this commit wrote it" checkable from the record alone.

    Raises :class:`CiteCheckUnavailable` when the check itself cannot run or when its span
    model disagrees with the rule's own enumeration; it never returns a partial answer,
    because a rung that silently skipped a file is the blindness this family calls a clean
    tree.
    """
    v = Path(vault)
    rng = _diff_range(v, commit)
    # Answered with git alone, and BEFORE the rule is loaded: `skill_lint` drags in
    # `app.prompt_builder` and through it `mcp`, and the overwhelming majority of vault
    # commits touch no served skill at all. The commit hook's own sweep
    # (`tests/test_no_runtime_paths_in_code.py`) launches every path-started rung with an
    # interpreter that has neither, and expects 0 — the same answer the sibling rails give
    # when there is nothing staged. A commit that writes no skill therefore costs two git
    # calls and no import, which is the fast path AND the reason that sweep does not file
    # this rung as a rung that cannot load.
    changes = [(letter, old, new) for letter, old, new in _staged_changes(v, rng)
               if letter != "D" and served_skill_slug(new) is not None]
    if not changes:
        return []
    rule = _load_rule()
    out: list[dict] = []
    seen: set[tuple[str, str, int]] = set()
    for letter, old, new in changes:
        slug = served_skill_slug(new)
        blob = _blob(v, new, commit)
        if blob is None:
            continue                    # not in the subject: this commit deletes it
        spans = _cite_spans(rule, blob)
        if {k for k, _, _ in spans} != set(rule._line_cites(blob)):
            # The span map and the ban must agree about which cites the file holds. A
            # mismatch means the rule stopped being a whole-file read over the object this
            # module hands it, and every answer after that would be an answer about a
            # corpus neither of them saw.
            raise CiteCheckUnavailable(
                f"{new}: span map and _line_cites disagree about the cites in this blob")
        offending = set(rule.check_line_cites(slug, blob))
        if not offending:
            continue
        added = _added_new_lines(v, rng, [s for s in (old, new) if s])
        if not added:
            continue                    # a pure rename, or a mode-only change
        for cite, first, last in spans:
            if cite not in offending:
                continue            # carried by LINE_CITE_EXEMPT for this skill
            if not added.intersection(range(first, last + 1)):
                continue            # context, not this commit's line (clause 2)
            key = (new, cite, first)
            if key in seen:
                continue
            seen.add(key)
            out.append({"path": new, "slug": slug, "line": first, "end_line": last,
                        "cite": cite, "status": letter})
    out.sort(key=lambda r: (r["path"], r["line"], r["cite"]))
    return out


def refusal_text(rec: dict) -> str:
    """The one refusal line for one offending cite.

    It has to carry the path, the line, the cite text itself, the re-point remedy and the
    exemption route with its condition, or the caller cannot act on it from the message
    alone. The remedy wording is the land rail's, so the two doors answer the same offence
    with the same two sentences and a writer learns one rule. Column 0 on purpose
    (#1070), and built in one place so a second door cannot describe it differently.
    """
    wrapped = (f" (spans lines {rec['line']}-{rec['end_line']}, broken across a newline)"
               if rec["end_line"] != rec["line"] else "")
    return (f"SKILL LINE CITE REFUSED: {rec['path']}: line {rec['line']} — this commit "
            f"{'adds' if rec['status'] in 'AC' else 'modifies'} a line citing "
            f"`{rec['cite']}`{wrapped}. A bare line number in a served skill goes stale "
            f"under the next editor and the skill outlives the edit (#4718). Remedy — "
            f"re-point it to a symbol (`path.py::symbol`), which is what the repair of "
            f"#4911 did. If the number IS the evidence, as a dated witness is, add that "
            f"exact text to LINE_CITE_EXEMPT for `{rec['slug']}` in "
            f"`scripts/skill_lint.py` with the reason it is carried — that table is code, "
            f"so a cite already carried there is never refused by this door. A cite this "
            f"commit did NOT write is not refused either: only the lines in this commit's "
            f"diff are judged. Nothing here is deleted — the file's bytes stay, so edit "
            f"that line and stage it again (#4913).")


def findings(vault: str | Path,
             commit: str | None = None) -> tuple[list[dict], list[str], str]:
    """`(records, refusal_lines, why_unread)` — the triple both doors act on.

    Shaped like `skill_timezone_findings.findings`. `why_unread` non-empty means the check
    did not run, and a door that commits anyway has to say so out loud.
    """
    try:
        records = fresh_line_cites(vault, commit)
        return records, [refusal_text(r) for r in records], ""
    except CiteCheckUnavailable as exc:
        return [], [], f"skill line-cite check unavailable: {exc}"
    except Exception as exc:  # noqa: BLE001 — a rung that crashes is reported, not fatal
        return [], [], f"skill line-cite check failed: {type(exc).__name__}: {exc}"


def main(argv: list[str] | None = None) -> int:
    # `__doc__ or ""` because `python -OO` strips docstrings, and the AttributeError
    # that raises would reach the caller as a bare traceback whose exit code is 1 — the
    # code this tool returns for a REAL refusal.
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--vault", default=None,
                    help="vault root (default $LLOYD_VAULT, else the configured vault)")
    ap.add_argument("--json", action="store_true",
                    help="print the findings to stdout instead of the refusal block")
    ap.add_argument("--commit", default=None, metavar="REV",
                    help="judge this commit against its first parent instead of the index")
    args = ap.parse_args(argv)
    try:
        records = fresh_line_cites(_resolve_vault(args.vault), args.commit)
    except CiteCheckUnavailable as exc:
        print(f"SKILL LINE-CITE CHECK FAILED (not a clean read): {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 — same reason: 1 would read as a refusal
        print(f"SKILL LINE-CITE CHECK FAILED (not a clean read): "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
    if not records:
        return 0
    for rec in records:
        print(refusal_text(rec), file=sys.stderr)
    print(f"SKILL LINE CITE: {len(records)} cite(s) this commit writes anchor a line "
          f"number in {len({r['path'] for r in records})} served skill file(s).",
          file=sys.stderr)
    if not args.json:
        # The contract with `vault-commit.sh`: stdout carries the refused paths and
        # nothing else in this mode, so the door can pull them out of the index. A refused
        # line left in the index becomes the NEXT commit's line, and the next job's
        # snapshot gets refused for prose it never wrote (#3545's reasoning).
        for path in sorted({rec["path"] for rec in records}):
            print(path)
    return 1


def _resolve_vault(arg: str | None) -> Path:
    """`--vault`, else `$LLOYD_VAULT`, else the configured vault root.

    No `~/obsidian` fallback: guessing a vault is how a check runs against the wrong tree
    and refuses a commit for lines that are not in it. Unresolvable is a 3.
    """
    if arg:
        return Path(arg)
    env = os.environ.get("LLOYD_VAULT")
    if env:
        return Path(env)
    from app.data_root import vault_root  # noqa: PLC0415 — see the module header
    return Path(vault_root())


if __name__ == "__main__":
    raise SystemExit(main())
