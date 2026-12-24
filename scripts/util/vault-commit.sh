#!/bin/bash
# vault-commit.sh — branch-safe, attribution-honest wrapper for committing ~/obsidian.
#
# Background: see backlog #341. Multiple vault writers (autonomy-data-pipeline,
# nightly-reflection-*, nightly-skills-management, etc.) used raw
# `cd ~/obsidian && git add -A && git commit -m "..."` patterns. None of them
# checked which branch HEAD was on. When self_improve.py left HEAD on an
# experiment-* branch, those writers committed to the experiment branch
# instead of main, stranding the data.
#
# Background: see backlog #1070. The wrapper then staged the WHOLE tree and
# committed it under the *calling* job's message, so `git log` answered "who wrote
# this line" with "whoever committed last". Three incidents are still unattributed
# because of it: `0860640e` "autonomy-data-pipeline: pre-flight 2026-09-10"
# (21 files) is where the MEMORY.md one-line truncation first surfaces — its own
# clobber record still says the truncating writer is unidentified, because the
# truncating writer was not the committer; `fe1cada6` "skills-mgmt: pre-run
# snapshot" (34 files) captured the MEMORY.md copy of SOUL.md (#464, closed
# unattributed); and `3274963e` "skills-mgmt: pre-run snapshot" (44 files, +1599
# −99) is where autonomy task #51's silent `model: secondary` revert appears (#937,
# closed unattributed). A `pre-flight`/`pre-run snapshot` step runs before the job
# writes anything, so by construction each of those commits is somebody else's
# state under an innocent job's name.
#
# This wrapper enforces:
#   1. Never commit to a feature branch: if HEAD is not on main, force-checkout
#      main first (with a warning). #341.
#   2. Commit what the caller says it wrote. With a pathspec — `-- <path>…` — only
#      the named paths are staged and committed, and everything else stays dirty
#      for its own writer. `scripts/automod/vault_round.py` has staged exactly the
#      named paths since it was written; this wrapper now takes the same route, so
#      the two vault-landing paths do not diverge. #1070.
#   3. Say so when the caller cannot. Invoked with no pathspec while the tree holds
#      changes, the commit gets an `unattributed dirty state:` block in its body
#      naming every path it carries, and the same list goes to stderr for the job to
#      copy into its own run record. A pre-flight snapshot does commit state it did
#      not write; the message now says that instead of hiding it. #1070.
#   3b. Leave a vault land's paths out of that sweep entirely. A path named by a
#      marker under the automod state dir's `vault_lands/` whose land is still running
#      is not staged, stays dirty for that land, and is reported on stderr as
#      `LEFT DIRTY`. A snapshot that takes it costs the authorship #1070 exists to
#      protect and writes the land a false "nothing to commit on those paths"
#      refusal. No-pathspec mode only — see the block below. #5202.
#   3c. Refuse the commit outright, in BOTH modes, while a path the INDEX already holds
#      belongs to a land in flight — a path this wrapper did not stage is not its to
#      take, and `git commit` reads the index, so a snapshot could otherwise carry a
#      land's staged bytes and still tell that land its path was "left dirty". With no
#      pathspec any held path refuses the whole tree (#5230); with `-- <paths>` the call
#      is refused only when a held path falls under one of the paths the caller named
#      (#5231 — 55 of the 611 stranded-path ledger entries named a commit that could only
#      have been a path-scoped one). Nothing is committed, nothing is unstaged, exit 0,
#      and each arm prints its own countable line. See the block below.
#   3d. Leave a vault land's path out of a SCOPED commit as well, by SKIPPING rather
#      than refusing. With `-- <path>…`, a candidate whose dirt the INDEX does not hold
#      yet and whose path a live marker names is dropped from this call's `git add`,
#      stays dirty for that land, and is reported on stderr under `SCOPED SKIP`. Refusing
#      here instead — 3c's shape — would strand the caller's OWN writes for the minutes a
#      land stays open, while dropping a path out of an add touches no index entry, so
#      #5230's no-`git reset` ruling stands untouched. It is the arm #5263 lost its
#      `vault_land` row to on 2026-12-16: a land is dirty-unstaged for minutes and staged
#      for a sub-second moment, so the 3c refusal covered the rare instant and this leak
#      was the dominant one. Its own token, because the 2026-12-23 recheck counts
#      `LEFT DIRTY`, `STAGED BY A LIVE LAND` and `PATHSPEC COMMIT REFUSED` separately.
#      #5267.
#   4. Skip the commit cleanly (exit 0) if there is nothing to commit.
#   5. Before committing, print any autonomy task-status transition sitting in the
#      staged tree (see the autonomy-status block below). That step reports and
#      never blocks: it exists so a dispatch-killing `status` flip cannot be
#      certified by a commit message that talks about something else. #1127.
#   5b. Print every repo path a staged skill or task edit newly names that the
#      checkout does not have (the skill-path block below). Reports, never
#      blocks. #1969.
#   5c. Print a warning naming the fixture for every staged `skills/` or
#      `knowledge/` path that has a whole-file witness under `tests/fixtures/`,
#      with both sides' byte and newline counts (the witness block below).
#      Reports, never blocks, and prints nothing when nothing matches. #2381.
#   5e. Drop from the commit every `lloyd/bench/` card THIS commit ADDS whose stem has no
#      assertion set in the lloyd repo's `eval/autoresearch_assertions.yaml` (the bench
#      assertion rung below). This item is not one of the three report-only blocks above:
#      a keyless card is pulled out of the index, so it cannot reach the vault's main
#      through this door while it has no assertion rows — which is the asymmetry #3870
#      left open and #3974 closes. And unlike the four sibling rungs, a rail module this
#      script cannot import stops the commit outright: a guard that cannot read its own
#      input has no verdict to give, and committing through it is a blind check reading as
#      a clean tree. #3974.
#   6. With LLOYD_JOB set, commit as the job rather than as whoever `user.name`
#      says, and add a `Job:` trailer (see the job-identity block below). Unset
#      means no change of any kind to what this wrapper used to do. #668.
#
# Usage:
#   # Whole-tree snapshot; the commit says it carries state it cannot attribute:
#   ~/lloyd/scripts/util/vault-commit.sh "nightly-reflection: pre-flight $(date -u +%Y-%m-%d)"
#   # Only what this job wrote:
#   ~/lloyd/scripts/util/vault-commit.sh "autonomy-data-pipeline: $(date -u +%Y-%m-%d)" \
#       -- memory/ backlog/ autonomy/
#   LLOYD_JOB=nightly-reflection-knowledge-write ~/lloyd/scripts/util/vault-commit.sh "nightly: knowledge write 2026-09-20"
#   # …and the same scope, but reporting anything carried that this job did not write:
#   LLOYD_JOB=autonomy-data-pipeline LLOYD_JOB_WRITES="memory/vault-maintenance/2026-09-30.md" \
#       ~/lloyd/scripts/util/vault-commit.sh "autonomy-data-pipeline: 2026-09-30" \
#       -- memory/ knowledge/ backlog/ autonomy/
#
# A named path that holds no change is skipped, not fatal: a job names every
# segment it ever writes and usually dirties two of them.
#
# Environment:
#   VAULT_DIR   vault to commit (default ~/obsidian)
#   LLOYD_JOB   job name; when set, this commit is authored as lloyd-<job>
#               <<job>@jobs.lloyd.local> and carries `Job: <job>`. The one place
#               to change that spelling is the identity block below.
#   LLOYD_JOB_WRITES  the vault-relative paths THIS job wrote, colon-separated
#               (newlines work too, and padding around a separator is ignored),
#               honoured only alongside LLOYD_JOB. A path-scoped commit then
#               reports as unattributed every path it carries that is not on this
#               list — see the ownership block below.
#   LLOYD_AUTOMOD_STATE  automod state dir (default ~/.local/state/lloyd-automod),
#               read by the in-flight vault-land rung below for its `vault_lands/`
#               markers. Unset means the real state dir, which is what a nightly job
#               wants; a test points it at a fixture with no land in flight.
#
# Exit codes:
#   0 — committed successfully OR nothing to commit
#   2 — git operation failed (logged to stderr)
#   3 — invocation error (no message; an argument where a pathspec separator
#       belongs; a pathspec or a LLOYD_JOB_WRITES entry naming the whole tree;
#       LLOYD_JOB not a usable name)

set -euo pipefail

if [ $# -lt 1 ]; then
    echo "vault-commit.sh: usage: vault-commit.sh \"<commit message>\" [ -- <path>… ]" >&2
    exit 3
fi

MSG="$1"
shift

# The pathspec: everything after a bare ` -- `. A second argument that is NOT that
# separator is refused rather than ignored — silently dropping a path list is how a
# caller ends up believing it scoped a commit while the wrapper sweeps the whole
# tree under the caller's name, which is the defect this script exists to stop.
PATHSPEC=()
if [ $# -gt 0 ]; then
    if [ "$1" != "--" ]; then
        echo "vault-commit.sh: unexpected argument '$1'; paths must follow ' -- '" >&2
        exit 3
    fi
    shift
    if [ $# -lt 1 ]; then
        echo "vault-commit.sh: '--' given with no paths after it" >&2
        exit 3
    fi
    PATHSPEC=("$@")
fi

# `-- .` or `-- *` claims the whole tree is the caller's own work — the exact claim
# this wrapper was written to stop making — and a glob or an absolute path is not a
# path the ownership check below can compare against a staged path. Name the paths
# this job wrote, or pass no pathspec at all and let the commit report itself as
# unattributed.
for spec in ${PATHSPEC[@]+"${PATHSPEC[@]}"}; do
    case "$spec" in
        ''|'.'|'./'|*'*'*|'/'*|'./'*|*'..'*)
            echo "vault-commit.sh: pathspec '$spec' is not a scoped path; name the paths this job wrote, or omit the pathspec" >&2
            exit 3
            ;;
    esac
done

VAULT="${VAULT_DIR:-$HOME/obsidian}"

# The interpreter and the script's own directory, for the rungs below. Both used to
# live next to the first rung; the SQLite sidecar rung (#3236) has to run before the
# index readback — so that a path this wrapper refused is absent from the commit body
# and from the #1070 unattributed list, not merely absent from the commit — and a
# rung cannot define its own interpreter after the point it is called. Same
# resolution, same fallback, one place: the four rungs now read one `$PY`.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${LLOYD_PYTHON:-$SCRIPT_DIR/../../.venvs/lloyd/bin/python}"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || true)"
fi

# THE one prefix rule of this file: does `path` equal one of `specs`, or sit UNDER it?
# Exact match, or the slash boundary — so `memory/` covers `memory/audit/writes.jsonl`
# while `mem` does not cover `memory/x.md`. Comparing raw prefixes without the slash
# would let a declared `mem` claim a sibling directory called `memory/`, which is the
# same bug #1593 is about one layer up.
#
# It is defined up here, ahead of both callers, rather than at its first historical use
# (the #1070/#1867 ownership block, ~800 lines below) because the in-flight-vault-land
# INDEX arm at section 5a needs it to decide whether a land's held path falls inside the
# caller's own `-- <paths>` list (#5231), and that arm sits AHEAD of the `git add`. Two
# readings of "does this pathspec cover this path" in one script is how `mem` ends up
# claiming `memory/` at one door and not the other, so the newer door calls this
# function instead of restating it.
owns_one_of() {
    local path="$1"
    shift
    local spec
    for spec in "$@"; do
        spec="${spec%/}"
        if [ "$path" = "$spec" ] || [ "${path#"$spec"/}" != "$path" ]; then
            return 0
        fi
    done
    return 1
}

# Job identity (#668). A commit is attributed to the job that wrote it —
# `lloyd-<job> <<job>@jobs.lloyd.local>` plus a `Job: <job>` trailer — so
# `git log` can answer "which job wrote this" without reading the subject.
# Without LLOYD_JOB nothing here happens: the ambient identity and the message
# are exactly what they were, which is what leaves the human path and the
# automod-round path untouched. Refuses (exit 3) on a name that could not form
# a git identity, rather than committing a machine write under Alan by accident.
# The canonical spelling of both strings also lives in
# scripts/util/vault_commit_identity.py, which is the query side; tests/
# test_vault_commit_identity.py pins the two spellings against each other.
JOB="${LLOYD_JOB:-}"
if [ -n "$JOB" ]; then
    if ! [[ "$JOB" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
        echo "vault-commit.sh: LLOYD_JOB='$JOB' is not a usable job name (want [A-Za-z0-9][A-Za-z0-9._+-]*)" >&2
        exit 3
    fi
    GIT_ARGS=(-c "user.name=lloyd-$JOB" -c "user.email=$JOB@jobs.lloyd.local")
    TRAILER_ARGS=(--trailer "Job: $JOB")
else
    GIT_ARGS=()
    TRAILER_ARGS=()
fi

# The declared write list (#1867): the paths the invoking job actually wrote.
#
# #1070 gave a path-scoped commit its `unattributed dirty state:` block, but it
# computed ownership as "lies under one of the paths named on the command line".
# Nightly jobs name whole segments — `-- memory/ knowledge/ backlog/ autonomy/` is
# the literal in autonomy-data-pipeline's Post-Flight step — so every path inside a
# named segment was owned by construction and the block could never fire for one.
# The 2026-09-30 01:17Z run of that job ran that literal and committed
# `backlog/1866-*.md` (95 insertions to another job's in-flight item) plus the audit
# logger's append to `memory/audit/writes.jsonl` under the subject
# `autonomy-data-pipeline: 2026-09-29`, with no block in the body and nothing on
# stderr. That is `05aeb28a` (46 files under one job's subject) returning through the
# path-scoped door, and the safer-looking mode was the silent one: the same run's
# no-`--` pre-flight commit DID print the block, for all 15 paths it carried.
#
# A job that names its writes makes the comparison ask the question it was always
# meant to ask. OPT-IN by design: with the variable unset ownership stays what #1070
# implemented, so every human `git commit`, every call site that has not adopted the
# list, and every test written before it behave byte-for-byte as before. It needs
# LLOYD_JOB too — an invocation with no job identity has no own writes to check
# against, and honouring a declaration from an anonymous caller would let any commit
# silence the guard that exists to interrogate it.
#
# No existing attribution surface knew a job's paths, which is why this is a new
# variable rather than a reader for one: `memory/audit/writes.jsonl` records only the
# `vault_write` route (app/autonomy.py says so outright), and it is itself one of the
# foreign appends this hole swallows, so it cannot be the manifest either.
DECLARED=()
if [ -n "$JOB" ] && [ -n "${LLOYD_JOB_WRITES:-}" ]; then
    # One separator rule: `:` or newline, padding ignored. A vault path containing a
    # colon cannot be declared this way — measured 2026-09-30, `git -C ~/obsidian
    # ls-files | grep -c ':'` is 0, so nothing today needs the escape.
    _DECLARED=$(printf '%s' "${LLOYD_JOB_WRITES}" \
        | tr '\n' ':' \
        | sed -e 's/[[:space:]]*:[[:space:]]*/:/g' -e 's/^[[:space:]:]*//' -e 's/[[:space:]:]*$//')
    if [ -n "$_DECLARED" ]; then
        IFS=':' read -r -a _DECLARED_LIST <<< "$_DECLARED"
        for spec in ${_DECLARED_LIST[@]+"${_DECLARED_LIST[@]}"}; do
            # `a::b` and a trailing `:` survive the sed; an empty entry would match
            # nothing anyway, and dropping it keeps the list honest about its size.
            if [ -n "$spec" ]; then
                DECLARED+=("$spec")
            fi
        done
    fi
    # The same shapes a pathspec may not take, mirrored from the rail above:
    # declaring `.` or `*` claims every path in the vault as this job's own work,
    # which is the claim that disarms the guard, and a glob, an absolute path or a
    # `..` is not something the prefix comparison below can match a staged path
    # against. Refusing here rather than ignoring matters because an entry that
    # matches nothing is indistinguishable, in a commit body, from a job that
    # declared nothing.
    for spec in ${DECLARED[@]+"${DECLARED[@]}"}; do
        case "$spec" in
            '.'|'./'|*'*'*|'/'*|'./'*|*'..'*)
                echo "vault-commit.sh: LLOYD_JOB_WRITES entry '$spec' is not a scoped path; name the paths this job wrote, or leave the variable unset" >&2
                exit 3
                ;;
        esac
    done
fi

if [ ! -d "$VAULT/.git" ]; then
    echo "vault-commit.sh: $VAULT is not a git repo" >&2
    exit 2
fi

cd "$VAULT"

# Branch guard: never commit to a feature branch.
current=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "DETACHED")
if [ "$current" != "main" ]; then
    echo "vault-commit.sh: WARNING: HEAD on '$current' (expected main). Forcing checkout to main." >&2
    if ! git checkout -f main 2>&1; then
        echo "vault-commit.sh: ERROR: failed to checkout main" >&2
        exit 2
    fi
fi

TMP_CHANGED="$(mktemp)"
TMP_STAGED="$(mktemp)"
# #5230: the rung's answer about the index, and that answer's stderr, kept separate so the
# fail-open arm can relay what the rung actually said instead of swallowing it. This shell
# holds no copy of the index — the rung reads it (see the #5a section).
TMP_LANDSTAGED="$(mktemp)"
TMP_LANDSTAGEDERR="$(mktemp)"
# #5267: the scoped SKIP arm's rung answer and stderr, held back for the same reason and
# relayed only on a run that actually dropped something. The stderr has to be captured at
# all: the rung writes its per-path line there, and in pathspec mode this arm's line must
# be the only one of its kind a reader sees.
TMP_LANDHELD="$(mktemp)"
TMP_LANDHELDERR="$(mktemp)"
trap 'rm -f "$TMP_CHANGED" "$TMP_STAGED" "$TMP_LANDSTAGED" "$TMP_LANDSTAGEDERR" "$TMP_LANDHELD" "$TMP_LANDHELDERR"' EXIT

# Which paths hold a change? Ask `git status`, not `git add`: `git add -A -- p`
# dies with "fatal: pathspec 'p' did not match any files" whenever p is clean or
# absent, and a job names every segment it ever writes, so handing the caller's
# list straight to `git add` would turn a quiet night — the common case — into a
# failed commit step that strands the files the job DID write. `git status` answers
# an unmatched pathspec with no output instead. `-z` keeps every path literal (no
# quotePath escaping, no quoting around a name with a space), `--no-renames` keeps
# one path per record so the three-character status prefix is the only thing to
# strip, and `-uall` is what makes a directory of new files visible per-path.
SCAN=()
if [ ${#PATHSPEC[@]} -gt 0 ]; then
    SCAN=(-- "${PATHSPEC[@]}")
fi
if ! git status --porcelain=v1 -z --untracked-files=all --no-renames \
        ${SCAN[@]+"${SCAN[@]}"} > "$TMP_CHANGED"; then
    echo "vault-commit.sh: ERROR: git status failed" >&2
    exit 2
fi

mapfile -d '' -t RECORDS < "$TMP_CHANGED"
CHANGED=()
# #5267: the paths in `CHANGED` whose dirt the INDEX does NOT hold yet — the ones whose
# porcelain INDEX column is a space (worktree-modified or worktree-deleted against an
# index that matches HEAD) or `?` (untracked). Read off the status columns this loop is
# already parsing, so the index is still measured in exactly one place; this is a reading
# of `git status`'s second column, and the block above already reads the first for the
# `D`-and-absent case. It is the candidate list for the scoped SKIP arm below, and only
# that arm needs it: a path the index already holds cannot be skipped by withholding an
# add — `git commit` reads the index, so it rides in regardless and the run line would
# claim the opposite, which is the #5202 defect #5230 answers by refusing instead.
CHANGED_UNSTAGED=()
SKIPPED=()
for record in ${RECORDS[@]+"${RECORDS[@]}"}; do
    if [ -n "$record" ]; then
        path="${record:3}"
        # Skip a record whose INDEX column is `D` whose path is absent from the
        # worktree: the deletion is already recorded in the index, which is what
        # `git commit` reads, and `git add -A -- p` on an absent p dies with
        # "fatal: pathspec 'p' did not match any files" (rc 128), aborting the whole
        # commit under `set -euo pipefail`. #2245: another job's staged rename of the
        # promotions ledger to its dated witness name — which `--no-renames` reports as
        # exactly this record for the SOURCE — killed task #24's pre-flight snapshot and
        # its path-scoped commit for ~20 minutes, and both routes hit the same pathspec
        # because the source sits under a directory the scoped call names. The vault
        # commit that finally landed that rename is 7786c598.
        #
        # The `-e` test is what keeps this from being "skip anything absent". A plain
        # worktree deletion (` D p`, nothing staged) is absent too, and `git add -A --
        # p` SUCCEEDS for it because the pathspec matches the entry the index still
        # holds, so filtering on absence alone would quietly stop this wrapper
        # committing deletions. Only the first column separates the two: it is the
        # index's own answer about that path.
        if [ "${record:0:1}" = "D" ] && [ ! -e "$path" ]; then
            SKIPPED+=("$path")
            continue
        fi
        CHANGED+=("$path")
        if [ "${record:0:1}" = " " ] || [ "${record:0:1}" = "?" ]; then
            CHANGED_UNSTAGED+=("$path")
        fi
    fi
done

# 5a. #5230 / #5231: a path the INDEX already holds, owned by a land in flight, refuses
# this commit — the whole tree when no pathspec was passed, and the caller's own commit
# when a held path falls inside the paths it named.
#
# #5202 filtered `CHANGED` and so covered only paths the sweep was about to stage. A path
# the land had ALREADY staged is in the index, and `git commit` below takes the whole
# index, so the snapshot still carried it: measured at triage, a fixture run exited 0 and
# created a commit holding the land's staged path with `git status` empty afterwards — the
# land's own commit step then finds a clean tree and self-refuses, the #4734 shape — and
# the same stderr swore that path was "not staged, so it stays dirty for that land". False
# authorship over a path a live writer had claimed, a land stranded mid-write, and a run
# record quoting a sentence that was untrue the moment it was written.
#
# The lever is refusing, not repairing. `git reset`/`restore --staged` on that entry would
# hand the land a commit of its own paths minus one — a false green, worse than this false
# refusal — and committing only the paths that are NOT the land's is the same
# unattributed-authorship claim #1070 was written to stop. So nothing is committed, nothing
# is unstaged, the other dirt stays dirty and VISIBLE for the next cycle, and the land's
# path stays exactly as it left it.
#
# Three properties the owed-check depends on:
#   * Liveness is not reimplemented here. The candidate list goes to
#     `scripts/util/vault_land_holdings.py` — the same rung, the same stdin door, the same
#     `scripts.automod.state.live_vault_land_markers` the land's own retry refusal reads —
#     and `--index` is what switches the arm: the rung intersects the candidates with
#     `index_paths()` at answer time and prints its `IN THIS COMMIT'S INDEX` sentence
#     instead of `report_line`'s. This shell reads the answer and judges no pid.
#   * What it asks about is the index AS THIS PROCESS FOUND IT, which is why it sits HERE,
#     ahead of the `git add` further down: asking afterwards would find this snapshot's own
#     freshly-staged copies and refuse every unattributed sweep forever — the failure mode
#     the #5202 arm below exists to avoid. The rung is the only reader of the index in this
#     file apart from the #1070 readback: a shell-side read here would be a second
#     measurement of it, and the two sibling rung tests below order themselves by that
#     readback's literal. (#5267's scoped SKIP arm reads only the COLUMNS of the one
#     `git status` read further down — the same second column the `D`-and-absent test below
#     already reads — so it never asks the index a question of its own; `git diff --cached`
#     still has exactly the readers this bullet names.)
#   * The exit is 0, deliberately. A non-zero exit over a sub-second staging collision
#     would kill a nightly job that has nothing to do with the collision, and the dirt it
#     was going to record is still there for the next cycle. What must NOT be printed is
#     the clean-tree sentence: this tree is not clean, and a run record that says it is
#     would be the third false statement in one run.
#   * #5231 SCOPE: in `-- <paths>` mode the same answer refuses only when a held path
#     falls inside one of the caller's pathspecs, tested by `owns_one_of` — the same
#     slash-boundary rule the ownership block uses, so `skills/` is what strands the
#     nightly-reflection call (`-- autonomy/ memory/ skills/ backlog/ …`) over a land's
#     `skills/powerpoint/SKILL.md`, and a held `memory/x.md` does not refuse a commit
#     that named only `knowledge/`. That scoping is the ruling #5202 left owed and
#     #5230's clause 4 pinned as unchanged: measured by door over the ledger's 335
#     "nothing to commit on those paths" rows, 55 of the `held_by` path entries (30
#     distinct holder shas, newest 2026-12-12) name a commit whose body carries the
#     DECLARED-ownership sentence, which `OWNERSHIP=declared` can only write when a
#     pathspec was passed — so those losses all came through this door.
#     A held path outside EVERY pathspec still rides into the commit, because the
#     `git commit` at the end of this file takes the whole index: that residual is stated
#     as owed to the #4382 scratch-index route and is NOT cleared here.
#   * One token per ARM, so the owed-check can count the doors apart. The sweep's line
#     below is byte-unchanged from #5230 (it is what the 2026-12-23 recheck greps); the
#     pathspec arm's line carries `PATHSPEC COMMIT REFUSED` and deliberately carries
#     neither `STAGED BY A LIVE LAND` nor `committing NOTHING`, both of which the other
#     arm is counted by. Two countable lines, two countable rates.
#   * The rung's per-path lines are relayed only on a run that actually refuses. Their
#     sentence says the commit "is refused outright for the whole tree", which is true of
#     the sweep and of a scoped refusal, and false of a pathspec run that goes ahead —
#     and relaying a false verdict is the #5202 "not staged" defect again. A scoped run
#     that carries a foreign held path is still recorded, by #1070's unattributed block,
#     which names every staged path the caller cannot show it wrote.
STAGED_LAND_HELD=()
HELD_IN_SCOPE=()
LAND_RUNG="$SCRIPT_DIR/vault_land_holdings.py"
STAGED_LAND_ARM_OK=1
if [ ! -f "$LAND_RUNG" ]; then
    echo "vault-commit.sh: in-flight vault-land (INDEX arm) CHECK SKIPPED (missing $LAND_RUNG)" >&2
    STAGED_LAND_ARM_OK=0
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: in-flight vault-land (INDEX arm) CHECK SKIPPED (no python interpreter)" >&2
    STAGED_LAND_ARM_OK=0
else
    # No candidate list and no stdin: `--index` means "answer about every entry the
    # index holds right now", so the index is measured once, in the rung. The same ask
    # serves both modes — which paths a land owns AND which of them the index holds —
    # and the only thing the pathspec door adds below is its own prefix test over the
    # answer. No pid is judged here in either mode: liveness is the rung's to decide.
    set +e
    "$PY" "$LAND_RUNG" --vault "$VAULT" --index </dev/null \
        > "$TMP_LANDSTAGED" 2> "$TMP_LANDSTAGEDERR"
    LAND_RC=$?
    set -e
    mapfile -t STAGED_LAND_HELD < "$TMP_LANDSTAGED"
    if [ "$LAND_RC" -gt 0 ]; then
        # The other arm's reading, applied to the index: an empty answer where the
        # index does hold land paths is indistinguishable from "no collision", and
        # trusting it would refuse every snapshot forever on a transient import
        # error. Commit, and say loudly that the index went unchecked.
        cat "$TMP_LANDSTAGEDERR" >&2
        echo "vault-commit.sh: in-flight vault-land (INDEX arm) CHECK FAILED (exit $LAND_RC); committing an index it could not check" >&2
        STAGED_LAND_ARM_OK=0
    elif [ ${#STAGED_LAND_HELD[@]} -gt 0 ]; then
        if [ ${#PATHSPEC[@]} -eq 0 ]; then
            # No pathspec means the caller claimed nothing, so every held path the
            # index holds is in this commit's way.
            HELD_IN_SCOPE=(${STAGED_LAND_HELD[@]+"${STAGED_LAND_HELD[@]}"})
        else
            for _held in ${STAGED_LAND_HELD[@]+"${STAGED_LAND_HELD[@]}"}; do
                if owns_one_of "$_held" "${PATHSPEC[@]}"; then
                    HELD_IN_SCOPE+=("$_held")
                fi
            done
        fi
        if [ ${#HELD_IN_SCOPE[@]} -gt 0 ]; then
            # The rung's own lines carry the path and its owner, which is what lets the
            # owed-check join this run to the land's failed row (that row names a PATH).
            # Relay them verbatim: re-saying them here would be a second rule about the
            # same path. This shell adds only the run line below.
            cat "$TMP_LANDSTAGEDERR" >&2
            if [ ${#PATHSPEC[@]} -eq 0 ]; then
                # One countable event per refusal: this line is the only place the token
                # appears, so it is what the owed-check counts.
                echo "vault-commit.sh: STAGED BY A LIVE LAND — committing NOTHING: ${#STAGED_LAND_HELD[@]} path(s) the index holds belong to a vault land in flight, each named above; they stay staged and untouched, and every other dirty path stays dirty for the next cycle (#5230)" >&2
            else
                # The same refusal through the scoped door, on its own countable line:
                # the token is unique to this arm so the two doors' collision rates stay
                # separable for the 2026-12-23 recheck.
                echo "vault-commit.sh: PATHSPEC COMMIT REFUSED — ${#HELD_IN_SCOPE[@]} path(s) the index holds belong to a vault land in flight AND fall under the paths this call named, each named above; no commit is created, those entries stay staged and untouched, and every other dirty path stays dirty for the next cycle (#5231, the door #5202 left owed and #5230 ruled in)" >&2
            fi
            exit 0
        fi
    fi
    if [ "$STAGED_LAND_ARM_OK" -eq 0 ]; then
        echo "vault-commit.sh: in-flight vault-land (INDEX arm) CHECK FAILED: the commit went ahead without checking the index against the lands in flight, so a land may find its paths committed under this message; if it does, read this commit's body for the foreign paths rather than assuming your write was lost (#5230)" >&2
    fi
fi

# 5a-bis. #5202: a vault land in flight owns the paths its marker names.
#
# `automod_vault_land` writes its vault files, then spends minutes in validation, the
# second reader's review and the code-agreement probe, and only then stages and commits.
# A no-pathspec snapshot landing inside that window commits those files under the
# snapshot's subject, and the land's own commit step — `scripts/automod/vault_round.py
# ::land`, which has its own `git add` and `git commit` and never calls this wrapper —
# finds a clean worktree for them and refuses itself. That is vault `6a167ad2d`
# ("skills-mgmt: pre-run snapshot (unattributed dirty state)", 2026-12-14 11:07:16Z)
# taking item 5199's two `skills/nightly-reflection-signals/*` paths 17 minutes into
# that land and two more named by a second live marker in the same commit: the land
# ledgered `ok: false` reading "nothing to commit on those paths", whose only stated
# remedy is reading a foreign commit body, and the round's prose reached main with
# `nightly-skills-management` as its `git blame` author. Measured at triage: 35 such
# rows since 2026-11-30, 39 of their 58 `held_by` path entries naming a
# `(unattributed dirty state)` commit, from all three snapshot producers.
#
# The lever is this array, not the `git add` below it: `CHANGED` is every changed path
# in the tree when no pathspec was passed, so filtering here is what leaves the land's
# bytes dirty and unstaged for the land to take. Liveness is not reimplemented here —
# `scripts/util/vault_land_holdings.py` asks `scripts.automod.state`, the same rule the
# land's own retry refusal reads, so no marker can be live to one door and dead to the
# other. Liveness rather than file EXISTENCE is the other half, and it is the common
# case: 5 of the 5 markers on disk at triage were dead (a land whose process died
# leaves its marker behind on purpose), so a skip keyed on existence would freeze the
# nightly snapshot on unowned paths forever.
#
# Two things THIS ARM does not do, both stated in the rung's docstring. It never
# UNSTAGES a held path another writer had already put in the index (`land()` stages and
# then commits with a plain `git commit`, so a `git reset` here would hand it a commit
# missing its own paths and a row saying the opposite) — that case is met by the block
# ABOVE, which refuses the commit instead of pulling the entry out (#5230, and #5231 for
# the scoped door), so the path is neither committed by this snapshot nor taken away from
# the land. And this SKIP arm does not fire when a pathspec was passed — the scoped door
# has its OWN skip, section 5a-ter below, which #5267 added and which is deliberately a
# separate block: a caller that named its paths needs two things the sweep does not, a
# candidate list narrowed to dirt the index does not hold and a report line of its own
# token, and reusing this one would have moved `LEFT DIRTY`, the literal the 2026-12-23
# recheck counts, onto a second door. The OTHER thing that changed under #5231 is the
# INDEX arm above: in pathspec mode it now refuses the whole call when a held path falls
# under one of the caller's paths.
HELD=()
if [ ${#PATHSPEC[@]} -eq 0 ] && [ ${#CHANGED[@]} -gt 0 ]; then
    LAND_RUNG="$SCRIPT_DIR/vault_land_holdings.py"
    if [ ! -f "$LAND_RUNG" ]; then
        echo "vault-commit.sh: in-flight vault-land CHECK SKIPPED (missing $LAND_RUNG)" >&2
    elif [ -z "$PY" ]; then
        echo "vault-commit.sh: in-flight vault-land CHECK SKIPPED (no python interpreter)" >&2
    else
        set +e
        HELD_PATHS="$(printf '%s\n' "${CHANGED[@]}" \
            | "$PY" "$LAND_RUNG" --vault "$VAULT" --paths-stdin)"
        LAND_RC=$?
        set -e
        if [ "$LAND_RC" -ne 0 ]; then
            # Fail-open on purpose, with the reason the sidecar rung gives: a door that
            # refuses on its own broken input strands every writer's state, which is
            # #2245's ~20 minutes of stranded commits. The rung prints its report to
            # this stderr, so only the paths it named are held.
            echo "vault-commit.sh: in-flight vault-land CHECK FAILED (exit $LAND_RC); staging every dirty path" >&2
        else
            while IFS= read -r held_path; do
                [ -n "$held_path" ] || continue
                HELD+=("$held_path")
            done <<< "$HELD_PATHS"
        fi
    fi
fi

if [ ${#HELD[@]} -gt 0 ]; then
    _LAND_KEPT=()
    for path in ${CHANGED[@]+"${CHANGED[@]}"}; do
        _land_hit=0
        for _held_path in "${HELD[@]}"; do
            if [ "$path" = "$_held_path" ]; then
                _land_hit=1
            fi
        done
        if [ "$_land_hit" -eq 0 ]; then
            _LAND_KEPT+=("$path")
        fi
    done
    CHANGED=(${_LAND_KEPT[@]+"${_LAND_KEPT[@]}"})
fi

# 5a-ter. #5267: the same SKIP through the SCOPED door.
#
# The block above is no-pathspec-only, so a call that passed `-- <paths>` staged and
# committed a path a LIVE marker owns whenever that path was dirty in the worktree and not
# yet staged — which is the state a land sits in for the whole of its run until its own
# commit step. That is the door that took item #5263's vault content on 2026-12-16:
# vault `a9b4abeff` (18:25:54 -0800, subject `autonomy-data-pipeline: 2026-12-17`) carries
# `autonomy/116-constraint-conflict-visibility-arms.md`, and its body reads "not on this
# job's declared write list (LLOYD_JOB_WRITES)" — a sentence only `OWNERSHIP=declared` can
# write, and `OWNERSHIP=declared` needs a non-empty pathspec — it is assigned only in the
# attribution block further down this file, where `DECLARED` and `PATHSPEC` are both
# non-empty. The producer's own documented call is `… -- memory/ knowledge/ backlog/
# autonomy/` (vault `skills/autonomy-data-pipeline/post-flight.md:19`), so the land's path
# was INSIDE the pathspec while `vault_lands/item-5263.json` was live, and #5263's ledger
# row is a blocking `vault_review kind: unsound` with NO `vault_land` row at all — the loss
# left no refusal behind to count.
#
# Why the 5a refusal did not cover it: `--index` answers only about paths the INDEX already
# holds, and a land holds its bytes in the INDEX for a sub-second moment between its own
# `git add` and its `git commit` while keeping them dirty-unstaged for the minutes of
# validation, review and the code-agreement probe before that. The uncovered subset was the
# dominant one, and #5231's own owed-check said so in numbers: 0 of the 55 historical
# carried paths fell OUTSIDE the carrying producer's pathspec.
#
# SKIP, not REFUSAL, and that is the shape this item asked for. Refusing a scoped call the
# way 5a refuses a sweep would strand the caller's OWN writes for the minutes a land stays
# open — six producer call sites pass whole directories (`memory/ knowledge/ backlog/
# autonomy/ skills/`), so one long land freezes every nightly commit behind it. Dropping a
# path from `CHANGED` touches no index entry and unstages nothing, so #5230's no-`git
# reset` ruling stands untouched and the land keeps both its bytes and its staging.
#
# Four properties this arm has to keep:
#   * Its candidates are `CHANGED_UNSTAGED`, not `CHANGED`. A path the index already holds
#     cannot be skipped by withholding an add: `git commit` below reads the index, so the
#     path would ride into the commit while this run's own line swore it "stays dirty for
#     that land" — the false sentence #5202 wrote and #5230 answered by REFUSING. That
#     case is 5a's, and 5a has already run by now: in pathspec mode it refuses the call
#     outright when such a path falls under one the caller named, and every path in
#     `CHANGED` does by construction.
#   * Liveness is still not reimplemented here. The same rung answers, over the same stdin
#     door, reading `scripts.automod.state.live_vault_land_markers` — the rule the land's
#     own retry refusal reads — with `--scoped` selecting only its report line's token. A
#     dead marker holds nothing out in this mode either (its path is staged and committed
#     as it was before #5267), which is the common case: the markers on disk at #5202's
#     triage were all dead.
#   * Fail-open, both ways, exactly as the sweep does: no rung file, or a rung that exits
#     non-zero, and every dirty path under the pathspec is staged and committed with a
#     `CHECK SKIPPED` / `CHECK FAILED` line saying the door went unchecked. A door that
#     fails closed on a transient import error strands every writer's state, which is
#     #2245's ~20 minutes. Those two lines name this arm `(SCOPED arm)`, NOT `(SCOPED SKIP
#     arm)`: the 2026-12-23 recheck counts this door by grepping `SCOPED SKIP`, and an
#     absence notice carrying that string would be counted as a dropped path by a reader
#     who then believes the arm held something out when it never ran. The label is the
#     arm's name in a sentence; `SCOPED SKIP` is a count.
#   * Exit 0, and the clean-tree sentence stays out of it. When the caller's whole scope
#     was the land's dirt, `CHANGED` is empty here — and the branch below that prints
#     "nothing to commit (clean tree on main)" is reachable in pathspec mode too, since
#     `git status` was scoped. It would tell the job its writes were committed, or never
#     existed, while they sit unstaged with an owner. `HELD` is what holds that branch
#     open, which is why the dropped paths are appended to it rather than kept separate.
SCOPE_HELD=()
if [ ${#PATHSPEC[@]} -gt 0 ] && [ ${#CHANGED_UNSTAGED[@]} -gt 0 ]; then
    if [ ! -f "$LAND_RUNG" ]; then
        echo "vault-commit.sh: in-flight vault-land (SCOPED arm) CHECK SKIPPED (missing $LAND_RUNG)" >&2
    elif [ -z "$PY" ]; then
        echo "vault-commit.sh: in-flight vault-land (SCOPED arm) CHECK SKIPPED (no python interpreter)" >&2
    else
        set +e
        "$PY" "$LAND_RUNG" --vault "$VAULT" --paths-stdin --scoped \
            < <(printf '%s\n' "${CHANGED_UNSTAGED[@]}") \
            > "$TMP_LANDHELD" 2> "$TMP_LANDSTAGEDERR"
        LAND_RC=$?
        set -e
        if [ "$LAND_RC" -ne 0 ]; then
            cat "$TMP_LANDSTAGEDERR" >&2
            echo "vault-commit.sh: in-flight vault-land (SCOPED arm) CHECK FAILED (exit $LAND_RC); staging every dirty path this call named" >&2
        else
            mapfile -t SCOPE_HELD < "$TMP_LANDHELD"
        fi
    fi
fi

if [ ${#SCOPE_HELD[@]} -gt 0 ]; then
    # The rung's per-path lines carry the path and its owner — what lets a reader join
    # this run to the land — and they are relayed verbatim, so this shell adds nothing to
    # a sentence it did not write. Unlike 5a's per-path lines these are true of a run that
    # goes on to commit: `SCOPED SKIP` says only that this call declined to stage the
    # path, which is exactly what happens when the caller's other dirt still lands.
    cat "$TMP_LANDSTAGEDERR" >&2
    _SCOPE_KEPT=()
    for path in ${CHANGED[@]+"${CHANGED[@]}"}; do
        _scope_hit=0
        for _held_path in "${SCOPE_HELD[@]}"; do
            if [ "$path" = "$_held_path" ]; then
                _scope_hit=1
            fi
        done
        if [ "$_scope_hit" -eq 0 ]; then
            _SCOPE_KEPT+=("$path")
        fi
    done
    CHANGED=(${_SCOPE_KEPT[@]+"${_SCOPE_KEPT[@]}"})
    # Appended, not kept in a parallel array: the empty-`CHANGED` branch below answers
    # "why is there nothing to add" from this one count, and a second array holding the
    # same answer is a second measurement of it.
    HELD+=(${SCOPE_HELD[@]+"${SCOPE_HELD[@]}"})
fi

if [ ${#CHANGED[@]} -eq 0 ]; then
    # A tree whose ONLY dirt belongs to a land in flight is not a clean tree, and the
    # clean-tree sentence below is the one a job's run record quotes as the reason
    # nothing happened. Printing it here would tell the snapshot's author that no state
    # was waiting anywhere, when the state is sitting there unstaged with an owner.
    # The per-path `LEFT DIRTY` lines are already on stderr; this says what came of them.
    # #5267: the scoped arm reaches here too, when the caller's whole named scope was the
    # land's dirt — its `SCOPED SKIP` lines are the ones named above, and the sentence is
    # true of both doors (nothing was committed, and the dirt stays dirty for its owner),
    # so it is not duplicated under a third token.
    if [ ${#HELD[@]} -gt 0 ]; then
        echo "vault-commit.sh: nothing committed — ${#HELD[@]} dirty path(s) belong to a vault land in flight and stay dirty for it, each named above (#5202)" >&2
        exit 0
    fi
    # Two different trees reach here. A genuinely clean one still takes the fast
    # exit; a tree whose only record was a deletion already in the index (a
    # lone staged `git rm`, with no destination to add) does not, because the index
    # is not clean and `git commit` would take it. Say nothing about a clean tree in
    # that case and let the readback below answer from the index — the same source of
    # truth the commit itself reads.
    if [ ${#SKIPPED[@]} -eq 0 ]; then
        echo "vault-commit.sh: nothing to commit (clean tree on main)" >&2
        exit 0
    fi
else
    git add -A -- "${CHANGED[@]}"
fi

# 5d. #3236: a live SQLite store's companion files never enter this commit — read
# out of the INDEX, then unstaged and named. The vault's `.gitignore` pair from
# #3230 covers `backlog/data/*.db-wal` / `-shm` and `*.sqlite*-wal` / `-shm`, and
# a pattern list is a hand-list over an open set (the 2026-09-20 class rule), so
# it misses two ways that are both measurable in the live vault today: the
# rollback-journal family has no pattern at all (`git check-ignore -v
# backlog/data/usage.db-journal` exits 1 where the same probe on `usage.db-wal`
# exits 0 at `.gitignore:48`), and both patterns are anchored at `backlog/data/`
# while store primaries live elsewhere too (`knowledge/graph.db`). And an ignore
# file has no authority over a path that is already in the index, so one
# `git add -f` by any writer commits a WAL regardless of what it matches. Why a
# rung rather than a tidier pattern: committing a DB next to a copy of its own
# WAL and SHM yields a snapshot whose restoration against any other copy of that
# store is a corruption recipe, and the sidecar is not what the commit was for.
#
# Report-only, on the ruling recorded at #3248 / #1969 / #2381 below and for the
# same reason: this wrapper commits other writers' state too, so one job's stray
# WAL must not strand every later job's snapshot — #2245's ~20 minutes of stranded
# task #4 commits is the scar. So: drop the companion from the index with
# `git reset -q --`, which leaves its bytes on disk (deleting a live store's WAL
# would be the destructive version of this fix), name it on stderr with its
# primary store and the `git rm --cached` that would untrack it, and commit the
# rest. The matcher is `sqlite_sidecar_findings.py`, sitting next to this script and
# imported by name, keyed on the companion suffixes ONLY: 33 tracked store witnesses
# under `backlog/data/` (`*.db` / `*.sqlite` / `*.sqlite3`, `kg.sqlite` among them)
# are what this `git add` exists to archive, so a rule keyed on
# `*.db` / `*.sqlite*` would hide a witness. That module is also imported by the
# other door — `scripts/automod/vault_round.py`'s `land()`, which has its own
# `git add` and `git commit` — because #2468 is what guarding one door and
# calling it coverage costs. `--unstage` performs the drop inside this one call;
# the module writes its refusals to stderr, which is this wrapper's stderr, and
# its exit code is informational only (1 = at least one companion found), so it
# is bounded by `set +e` and never decides whether the commit happens. The shape of
# the call — a rung beside the script, its SKIPPED line if it is not on disk, its
# nonzero exit swallowed — is the three existing pre-flight rungs below, and it
# runs BEFORE the index readback so the commit body and the #1070 unattributed
# list never name a path this wrapper decided not to take.
SIDECAR_RUNG="$SCRIPT_DIR/sqlite_sidecar_findings.py"
if [ ! -f "$SIDECAR_RUNG" ]; then
    echo "vault-commit.sh: SQLite sidecar CHECK SKIPPED (missing $SIDECAR_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: SQLite sidecar CHECK SKIPPED (no python interpreter)" >&2
else
    SIDECAR_ARGS=(--vault "$VAULT" --unstage)
    if [ "${#PATHSPEC[@]}" -gt 0 ]; then
        for P in "${PATHSPEC[@]}"; do SIDECAR_ARGS+=(--path "$P"); done
    fi
    set +e
    "$PY" "$SIDECAR_RUNG" "${SIDECAR_ARGS[@]}"
    SIDECAR_RC=$?
    set -e
    # Exit 1 IS the refusal: the module returns 1 when it found a companion, so a
    # warning there would put a scary line in the log of every run the guard caught
    # — and only the caught runs. Anything past 1 is the rung itself failing
    # (argparse's 2, an uncaught exception's 1 after a traceback, an unreadable
    # vault), which is worth saying because in that case nothing was unstaged and
    # the commit below will take the WAL with it.
    if [ "$SIDECAR_RC" -gt 1 ]; then
        echo "vault-commit.sh: SQLite sidecar CHECK FAILED (exit $SIDECAR_RC); committing whatever the index holds" >&2
    fi
fi

# #3881: a line THIS commit writes puts a wrong-zone clock into a skill template.
# `scripts/skill_timezone.py` defines the class once, and the land rail
# (`scripts/automod/vault_round.py::skill_timezone_errors`) has refused it at
# `automod_vault_land` since #1189/#2454 — but that door's selector is
# `skills/*/SKILL.md`, and the violation the vault actually carries today is in a DETAIL
# file: `skills/nightly-reflection-knowledge-write/step-1-and-commit-detail.md` line 110
# interpolates `$(date +%Y-%m-%d)` into a `vault-commit.sh` subject, which is the very
# command this wrapper runs. So the class entered this door unrefused, and the file that
# teaches the nightly writer how to commit is the file carrying the defect: land time
# cannot see a detail file, and this door is the one that writes one.
#
# HARD-REFUSED, like the two rungs below and for their shared reason: printing is proved
# insufficient — #3589's `status` printed `orphan rows: 7` for three weeks before the
# fold, and #1112 found THIS class's check gate-passed on two branches and never merged.
# What makes a refusal satisfiable rather than a nightly-wide red is that the check is
# DIFF-RELATIVE: only lines inside a `+` range of this commit's own staged diff are
# judged, so the pre-existing line above and the 14 violations across 8 archived
# SKILL.md files never freeze a batch they are not in. A whole-body check over touched
# files would wedge the nightly writer, which touches that detail file every cycle and
# commits a batch spanning `memory/ lloyd/ people/ projects/ knowledge/ skills/
# backlog/ autonomy/`.
#
# The matcher is `skill_timezone_findings.py` beside this script. It reads the INDEX and
# the staged blob, never the working tree, because a scoped commit (#1867, #2245) can
# leave a fix dirty and unstaged — and the commit that ships the bad line anyway is the
# commit this rung exists to catch. Refused paths come back on stdout one per line and
# are pulled out of the index below for the #3545 reason: a refused path left staged
# becomes the NEXT commit's path, and the next job's snapshot is then refused for prose it
# never wrote. The bytes stay on disk, so editing the line and re-staging is the whole
# remedy. Exit 1 is the refusal; past 1 is the rung failing, said out loud because a check
# that goes blind looks exactly like a tree with no violations. The land rail is NOT
# widened to detail files in this change: its check is whole-body, so widening it would
# refuse every round that touches the file above. That asymmetry is a standing ruling.
TIMEZONE_RUNG="$SCRIPT_DIR/skill_timezone_findings.py"
if [ ! -f "$TIMEZONE_RUNG" ]; then
    echo "vault-commit.sh: skill timezone-literal CHECK SKIPPED (missing $TIMEZONE_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: skill timezone-literal CHECK SKIPPED (no python interpreter)" >&2
else
    set +e
    TIMEZONE_PATHS="$("$PY" "$TIMEZONE_RUNG" --vault "$VAULT")"
    TIMEZONE_RC=$?
    set -e
    if [ "$TIMEZONE_RC" -eq 1 ]; then
        while IFS= read -r TIMEZONE_PATH; do
            [ -n "$TIMEZONE_PATH" ] || continue
            # `|| true`, the reason stated in the orphan rung: a vault whose first commit
            # is the one being refused has no HEAD entry for `reset` to consult.
            git -C "$VAULT" reset -q -- "$TIMEZONE_PATH" || true
        done <<< "$TIMEZONE_PATHS"
        # Column 0 and before the index readback below, for the #1070 reason that governs
        # the no-change block. Single-quoted because the remedy names a command
        # substitution: in double quotes bash would run `date` and print today's digits
        # where the fix is spelled. The per-line refusal — path, line number, and the
        # rule's own reason — came out of the rung on this same stderr.
        echo 'vault-commit.sh: SKILL TIMEZONE-LITERAL CHECK REFUSED the commit above: nothing is committed, and the files named are pulled out of the index (their bytes are untouched, so re-staging an edited line is the whole fix). Change each line named to read the clock in UTC: a commit subject takes `$(date -u +%F)`, not `$(date +%F)`, and a displayed time takes a `date -u +%Y-%m-%dT%H:%M:%SZ` stamp or one derived from a clock (#3881).' >&2
        exit 1
    elif [ "$TIMEZONE_RC" -gt 1 ]; then
        echo "vault-commit.sh: skill timezone-literal CHECK FAILED (exit $TIMEZONE_RC); committing whatever the index holds" >&2
    fi
fi

# #4913: a line THIS commit writes puts a bare line-number cite into a served SKILL.md.
# `scripts/skill_lint.py::check_line_cites` defines the class once, and the land rail
# (`scripts/automod/vault_round.py::skill_line_cite_errors`, #4806) has refused it at
# `automod_vault_land` since — but that door sees only the paths a round hands it, and the
# lane that actually writes served skills at night commits through THIS wrapper, which ran
# its eight checks with no cite check among them. At #4913's base `grep -in cite` over this
# 906-line script answered nothing, and `git grep -n check_line_cites` reached the ban from
# exactly one commit door. A guard on one of two write surfaces is not a guard (#2468).
#
# The class arrived here unrefused three times in four days: vault `7e0498a2e` (2026-12-03,
# #4805), #4832, and vault `281f96324` "nightly: knowledge write 2026-12-06", which put a
# line cite for the autonomy module back into a skill three days after #4858 had moved that
# skill's cites out (#4911) — reddening four nodes of `tests/test_skill_lint_gates.py` at
# `main`, where the gate's `base_probe` files them as not-the-round's and passes every later
# promotion over the red tree. And `a9d39fad4` (2026-12-08) added one more cite that survives
# only because the carry table already names it: the exemption map, not any door, is what
# kept `main` green.
#
# HARD-REFUSED, like the timezone rung above and for its shared reason: printing is proved
# insufficient — the reporting copy is a pytest node over the live corpus that speaks hours
# after the write, by which time nobody holding the commit is in the room. What makes a
# refusal satisfiable rather than a nightly-wide red is that the check is DIFF-RELATIVE: only
# cites inside a `+` range of this commit's own staged diff are judged, so the ~135
# grandfathered carries in the served corpus and every re-stage of an untouched skill commit
# exactly as they do now. That relativity is the answer to the objection the land rail
# records against widening — `LINE_CITE_EXEMPT` is CODE, so a lane that LOSES a carry has no
# edit it is allowed to make in answer — because the only lines refused here are lines this
# commit added, and the author's remedy is to re-point them to a symbol, which is precisely
# what #4911's repair did.
#
# The matcher is `skill_line_cite_findings.py` beside this script, and it imports the ban
# rather than restating it: no pattern of this rung's own exists, so the two doors cannot
# disagree about what the class is. It reads the INDEX and the staged blob, never the working
# tree, because a scoped commit (#1867, #2245) can leave a fix dirty and unstaged — and the
# commit that ships the bad cite anyway is the commit this rung exists to catch. Scope is the
# land rail's scope: served `skills/<slug>/SKILL.md`, two slashes, nothing deeper. A skill's
# sibling `.md` is NOT refused, on two settled rulings rather than an oversight — #4776's
# owed-check keeps the graded ban `.py`-only, and #4718's closed ledger rules against
# widening to sibling files, which are dated-witness archives whose figures must be carried
# and re-dated, never re-pointed. Refused paths come back on stdout one per line and are
# pulled out of the index below for the #3545 reason: a refused path left staged becomes the
# NEXT commit's path, and the next job's snapshot is then refused for prose it never wrote.
# The bytes stay on disk, so editing the line and re-staging is the whole remedy. Exit 1 is
# the refusal; past 1 is the rung failing, said out loud because a check that goes blind looks
# exactly like a corpus with no stale cites.
LINE_CITE_RUNG="$SCRIPT_DIR/skill_line_cite_findings.py"
if [ ! -f "$LINE_CITE_RUNG" ]; then
    echo "vault-commit.sh: skill line-cite CHECK SKIPPED (missing $LINE_CITE_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: skill line-cite CHECK SKIPPED (no python interpreter)" >&2
else
    set +e
    LINE_CITE_PATHS="$("$PY" "$LINE_CITE_RUNG" --vault "$VAULT")"
    LINE_CITE_RC=$?
    set -e
    if [ "$LINE_CITE_RC" -eq 1 ]; then
        while IFS= read -r LINE_CITE_PATH; do
            [ -n "$LINE_CITE_PATH" ] || continue
            # `|| true`, the reason stated in the orphan rung: a vault whose first commit
            # is the one being refused has no HEAD entry for `reset` to consult.
            git -C "$VAULT" reset -q -- "$LINE_CITE_PATH" || true
        done <<< "$LINE_CITE_PATHS"
        # Column 0 and before the index readback below, for the #1070 reason that governs
        # the no-change block. Single-quoted because the remedy spells backticks: in double
        # quotes bash would run them. The per-line refusal — path, line, cite and the two
        # ways out — came out of the rung on this same stderr.
        echo 'vault-commit.sh: SKILL LINE-CITE CHECK REFUSED the commit above: nothing is committed, and the files named are pulled out of the index (their bytes are untouched, so re-staging an edited line is the whole fix). Change each cite named to a symbol — `path.py::symbol`, not a bare line number — or, if the number is itself the evidence, carry it in LINE_CITE_EXEMPT in scripts/skill_lint.py with the reason (#4913).' >&2
        exit 1
    elif [ "$LINE_CITE_RC" -gt 1 ]; then
        echo "vault-commit.sh: skill line-cite CHECK FAILED (exit $LINE_CITE_RC); committing whatever the index holds" >&2
    fi
fi

# #3589: a commit that removes a loaded index line and leaves its ledger row live.
# `lloyd/MEMORY.md` and `lloyd/USER.md` are the prompt's own index, and
# `lloyd/memory/memory-md-ledger.md` / `user-md-ledger.md` carry one row per line —
# the row is the record, the line is the hook that reaches it. Dream #47's fold (vault
# `085f714b`, 2026-10-29) deduped seven loaded lines, named NEITHER ledger in its
# `--stat`, and stranded seven rows; `memory_ledger.py retire`, the ledger's only
# deleter, has refused that whole file ever since, against a ledger at 86,023 B of the
# derived bound then in force (the multiple has moved twice since; #4881 is the
# current one, and `app/memory_ceiling.LEDGER_MULTIPLIER` is the number of record).
#
# HARD-REFUSED, unlike every other rung in this file, and the difference is a stray
# file versus a stranded row. `git reset -q --` is the right repair for a WAL because a
# WAL is never what a commit was for; unstaging a ledger row here would be quietly
# rewriting what another caller decided to commit, and the repair is to stage the
# ledger too. Warning alone is the state that produced the seven: `status` prints
# `orphan rows: 7`, and `validate_memory_index.py` has said since `d13514fa`
# (2026-10-08) that its counts are report-only BY DECISION (#2415 owed ruling 2) —
# three weeks before the fold. Printing is proved insufficient, so what refuses is a
# call site on the diff.
#
# The matcher is `ledger_strand_findings.py` beside this script — the same module the
# OTHER door imports (`scripts/automod/vault_round.py::land()`, which has its own `git
# add` and its own `git commit` and never calls this wrapper; #2468 again), and it
# reads the INDEX and only this commit's diff, never the whole-tree orphan count. So
# the seven rows already sitting undispositioned cannot redden a commit that did not
# create them, which is what keeps this rung from becoming the nightly-wide red that
# owed ruling 2 withheld. Exit 1 is the refusal; anything past 1 is the rung failing,
# said out loud rather than read as clean, because a check that goes blind looks
# exactly like a tree with no orphans.
#
# #4382: scoped to the caller's declared writes. The matcher reads the WHOLE index, so
# one job's staged loaded-index removal used to refuse every other job's commit too
# (the 2026-11-19 nightly chain, #4301). With a declared list (the same condition the
# ownership block below uses: LLOYD_JOB + LLOYD_JOB_WRITES + a pathspec) a finding in a
# loaded file outside that list is another job's: the rung warns, prints its path on
# stdout, and this commit is made WITHOUT it — through a scratch copy of the index, so
# the real index keeps it staged for the job that owes the disposition. It is never
# unstaged (a quietly unstaged loaded-memory shrink is hidden, not retired) and never
# committed here (that would strand the row under this job's name). With no declared
# list every finding still hard-refuses, exactly as before.
STRAND_RUNG="$SCRIPT_DIR/ledger_strand_findings.py"
STRAND_EXCLUDE=()
STRAND_ARGS=(--vault "$VAULT")
if [ ${#DECLARED[@]} -gt 0 ] && [ ${#PATHSPEC[@]} -gt 0 ]; then
    STRAND_ARGS+=(--paths "$(IFS=:; printf '%s' "${DECLARED[*]}")")
fi
if [ ! -f "$STRAND_RUNG" ]; then
    echo "vault-commit.sh: ledger strand CHECK SKIPPED (missing $STRAND_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: ledger strand CHECK SKIPPED (no python interpreter)" >&2
else
    set +e
    STRAND_FOREIGN="$("$PY" "$STRAND_RUNG" "${STRAND_ARGS[@]}")"
    STRAND_RC=$?
    set -e
    if [ "$STRAND_RC" -eq 0 ] && [ -n "$STRAND_FOREIGN" ]; then
        mapfile -t STRAND_EXCLUDE <<< "$STRAND_FOREIGN"
        echo "vault-commit.sh: LEDGER STRAND left to its owner: ${#STRAND_EXCLUDE[@]} loaded index file(s) staged by another job stay staged and are NOT in this commit: ${STRAND_EXCLUDE[*]} (#4382)" >&2
    fi
    if [ "$STRAND_RC" -eq 1 ]; then
        # Column 0 and before the index readback below, for the #1070 reason that
        # governs the no-change block: an indented leading token does not survive
        # reaching a caller as the first thing they read. The per-line refusal naming
        # the removed index line and the ledger that owes the disposition came out of
        # the rung, on this same stderr.
        echo "vault-commit.sh: LEDGER STRAND CHECK REFUSED the commit above: nothing is committed and nothing is unstaged. Disposition each row in the same commit — delete it, or move it to lloyd/reviews/<ledger>-archive.md with a reason naming the removed line (#2415) — and commit the index and its ledger together (#3589)." >&2
        exit 1
    elif [ "$STRAND_RC" -gt 1 ]; then
        echo "vault-commit.sh: ledger strand CHECK FAILED (exit $STRAND_RC); committing whatever the index holds" >&2
    fi
fi

# #3545: a topic file THIS commit adds that nothing links. Hard-refused, like the
# strand rung above and for the same reason — a warning is the state that produced the
# orphans, not a fix for them. `scripts/memory/validate_memory_index.py` has reported
# `topic_files_unlinked` since #2399 and its counts are report-only BY DECISION
# (#2415 owed ruling 2); the nightly knowledge write's Step 2.5 says in prose that the
# `→ topics/<slug>` line goes in the same commit, and of the 29 topic-file adds under
# `lloyd/memory/` since 2026-09-25, 12 landed without one — 41%, six of them from a
# `nightly-reflection: pre-flight …` sweep commit, with vaults `871da02a` and
# `3b962ad7` committing while the validator was red. Prose plus a printed count is what
# was tried; the file it refuses is a rule nobody can read.
#
# Scope is `--diff-filter=A`: only a topic file this commit ADDS can be its author's
# fault, and this wrapper also commits other writers' dirty state, so a whole-tree
# count here would be the nightly-wide red #2415's owed ruling 2 correctly withheld and
# #2245's stranded-commit failure mode all over again — 17 of those 29 adds already
# link in the same commit, so the rail is satisfiable, not fatal. It reads the STAGED
# `lloyd/MEMORY.md` (`git show :lloyd/MEMORY.md`), never the file on disk, because a
# scoped commit (#1867, #2245) can carry a hook line that is dirty and unstaged, and
# the commit that leaves an orphan red is the commit this item was filed about.
#
# The second door is `scripts/automod/vault_round.py::land()`, which imports the same
# module — it has its own `git add` and its own `git commit` and never calls this
# wrapper, so a guard here alone is a guard on one of two write surfaces (#2468).
ORPHAN_TOPIC_RUNG="$SCRIPT_DIR/orphan_topic_findings.py"
if [ ! -f "$ORPHAN_TOPIC_RUNG" ]; then
    echo "vault-commit.sh: orphan topic-file CHECK SKIPPED (missing $ORPHAN_TOPIC_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: orphan topic-file CHECK SKIPPED (no python interpreter)" >&2
else
    # On a refusal the rung prints its refused paths, one per line, on stdout (and its
    # refusal text on stderr), which is what the loop below pulls out of the index.
    # Pulling them is the part the strand rung above does NOT do and must not: a strand
    # is a modification of a file the next commit will fix anyway, whereas a staged ADD
    # left in the index becomes the NEXT commit's add — `git commit` commits the index,
    # not the pathspec — so a refusal that only exited would hand this rail's own
    # refusal to whichever job commits next, refusing it for a file it never authored.
    # `git reset -q -- <path>` on a newly-added path drops it from the index and leaves
    # the bytes on disk: the writer's note survives, and re-staging it with the hook line
    # is the whole remedy. `|| true` because reset has no HEAD to consult in a vault
    # whose first commit is the one being refused.
    set +e
    ORPHAN_TOPIC_PATHS="$("$PY" "$ORPHAN_TOPIC_RUNG" --vault "$VAULT")"
    ORPHAN_TOPIC_RC=$?
    set -e
    if [ "$ORPHAN_TOPIC_RC" -eq 1 ]; then
        while IFS= read -r ORPHAN_TOPIC_PATH; do
            [ -n "$ORPHAN_TOPIC_PATH" ] || continue
            git -C "$VAULT" reset -q -- "$ORPHAN_TOPIC_PATH" || true
        done <<< "$ORPHAN_TOPIC_PATHS"
        # Column 0 and before the index readback below, for the #1070 reason that
        # governs the no-change block: an indented leading token does not survive
        # reaching a caller as the first thing they read. The per-path refusal naming
        # both remedies — stage the index line, or write the ledger's disposition row —
        # came out of the rung on this same stderr.
        echo "vault-commit.sh: ORPHAN TOPIC FILE CHECK REFUSED the commit above: nothing is committed, and the topic files named are pulled out of the index (their bytes are untouched, so re-staging one with its lloyd/MEMORY.md line is the whole fix). Either stage the lloyd/MEMORY.md line ending → topics/<slug> for each path named, or write the '**Topic file disposition:**' row into lloyd/reviews/memory-md-retired.md (#3545)." >&2
        exit 1
    elif [ "$ORPHAN_TOPIC_RC" -gt 1 ]; then
        echo "vault-commit.sh: orphan topic-file CHECK FAILED (exit $ORPHAN_TOPIC_RC); committing whatever the index holds" >&2
    fi
fi

# 5e. #3974: a bench card THIS commit ADDS whose stem has no assertion set behind it.
# `app/harness/bench_authoring.py` refuses such a card on four writer lanes, and #3870
# (`b6feeef0`) put the same refusal on the other door onto the vault's main,
# `scripts/automod/vault_round.py::land()`. This door had no bench reference of any kind,
# which is how bench_024–028 got in: `d1c89cf81`, `bf8be644e`, `dc72ec91a`, each a
# `pre-flight … (unattributed dirty state)` snapshot — the whole-tree `git add` route this
# wrapper still runs nightly (`cd53c4ef6`, `52007a4da` are two of them, 2026-11-08). #3870's
# own land-rail comment said it "does NOT close `scripts/util/vault-commit.sh`, the second
# door"; the owed-check ruling of 2026-11-09 settled that scope question and filed #3974 as
# its follow-up. The two doors disagreed on one input, measured: the sweep committed
# `lloyd/bench/bench_99_premise_repro.md` at exit 0 while the rail refused that path.
#
# The decision is the rail's, not a second one: `bench_assertion_findings.py` beside this
# script imports `app.harness.bench_authoring` and answers through
# `RAIL.bench_card_landing_defect(path, exists_at_head=…, table_path=…)` over
# `git diff --cached --diff-filter=A` limited to `lloyd/bench/` — the two calls
# `vault_round.py::_bench_card_assertion_errors` makes — so the doors cannot disagree about
# the stem rule, the key lookup or the wording. Scope is one commit's staged ADDS and never
# a whole-tree count, for the #2415 owed-ruling-2 reason the orphan rung above spells out:
# this wrapper commits other writers' state, so a tree count would refuse a batch for a
# card its author never touched. `exists_at_head` comes from `git cat-file -e HEAD:<path>`
# in $VAULT, which is why editing a card that main already holds is never refused even with
# its key missing — that edit is the only thing that can fix it.
#
# DROPPED, not refused, and that is the considered difference from the orphan and timezone
# rungs above. Their remedy is a vault file the same commit can carry (stage the
# `lloyd/MEMORY.md` hook line); this one's is `eval/autoresearch_assertions.yaml` in the
# LLOYD REPO, which a nightly vault snapshot can neither include nor wait for. `git reset`
# then `exit 1` there leaves the card dirty, the next bare invocation re-stages it, and
# every pre-flight commit afterwards is refused over a file no job inside the vault can fix
# — the nightly-wide red #2415's owed ruling 2 deliberately withheld, which #3870's ruling
# warned about by name. So this takes the SQLite sidecar rung's shape (#3236): pull the path
# out of the index with `git reset -q --` (`|| true`, the reason stated in the orphan rung —
# a vault whose first commit is the one being answered has no HEAD for `reset` to consult),
# say so at column 0 BEFORE the index readback below so the path appears in neither the
# commit body nor the #1070 `unattributed dirty state:` list, and let the rest commit. The
# trade-off is recorded on the item: a permanently keyless card is dropped repeatedly
# rather than screaming, and the owed check watches real nightly traffic for exactly that.
#
# FAILS CLOSED where the four siblings fail open, and only for its own missing rail: exit 4
# means `app.harness.bench_authoring` could not be imported, which is this guard going
# blind rather than a writer's defect — never transient, nobody's fault, and committing
# through it is a blind check reading as a clean tree. Any other exit past 1 (3: the vault
# would not answer `git diff --cached`) stays the siblings' branch, because that one can be
# a transient git condition and a freeze here is every job's snapshot.
BENCH_RUNG="$SCRIPT_DIR/bench_assertion_findings.py"
if [ ! -f "$BENCH_RUNG" ]; then
    echo "vault-commit.sh: bench assertion CHECK SKIPPED (missing $BENCH_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: bench assertion CHECK SKIPPED (no python interpreter)" >&2
else
    # On a drop the rung prints its paths one per line on stdout (reasons on stderr), which
    # is what the loop below pulls out of the index.
    set +e
    BENCH_PATHS="$("$PY" "$BENCH_RUNG" --vault "$VAULT")"
    BENCH_RC=$?
    set -e
    if [ "$BENCH_RC" -eq 1 ]; then
        while IFS= read -r BENCH_PATH; do
            [ -n "$BENCH_PATH" ] || continue
            git -C "$VAULT" reset -q -- "$BENCH_PATH" || true
            # Column 0 and before the index readback below, for the #1070 reason that
            # governs the no-change block: an indented leading token does not survive
            # reaching a caller as the first thing they read. The rail's own per-path
            # sentence came out of the rung on this same stderr; this is the version whose
            # remedy a caller of THIS door can perform. The rail's text says the rows go in
            # "the SAME round as the card", and a sweep commit has no round and no repo —
            # so the line says where the rows live and that they have to be there first,
            # and never tells the caller to fix anything in the commit in front of it.
            echo "vault-commit.sh: BENCH ASSERTION DROP: $BENCH_PATH is out of this commit — its stem has no assertion set in eval/autoresearch_assertions.yaml, which is a file of the lloyd repo (the checkout this script runs from), not of the vault. Its assertion rows have to land THERE first — a repo change, reviewed and merged like any other — and only then can this door carry the card. The path's bytes are untouched on disk, so its author can re-stage it once the rows exist; nothing else in this commit is affected (#3974, #3870's second door)." >&2
        done <<< "$BENCH_PATHS"
    elif [ "$BENCH_RC" -eq 4 ]; then
        echo 'vault-commit.sh: bench assertion CHECK FAILED CLOSED (exit 4): bench_authoring could not be imported, so this door has no verdict to give and refuses the commit rather than committing whatever the index holds. Nothing is committed. Repair the interpreter or the checkout that owns app/harness/bench_authoring.py (#3974).' >&2
        exit 1
    elif [ "$BENCH_RC" -gt 1 ]; then
        echo "vault-commit.sh: bench assertion CHECK FAILED (exit $BENCH_RC); committing whatever the index holds" >&2
    fi
fi

# Read the answer back off the index rather than trusting the list above: `git
# commit` commits the index, so anything another writer left staged is in this
# commit whether this invocation named it or not, and the message has to account
# for it. A pathspec that scoped the commit therefore still owes an accounting for
# somebody else's staged entry, and it gets one below.
git diff --cached --name-only -z > "$TMP_STAGED"
mapfile -d '' -t STAGED < "$TMP_STAGED"
if [ ${#STRAND_EXCLUDE[@]} -gt 0 ]; then
    # #4382: what this commit will carry is the index minus the foreign strands.
    _KEPT=()
    for path in ${STAGED[@]+"${STAGED[@]}"}; do
        _keep=1
        for _ex in "${STRAND_EXCLUDE[@]}"; do
            if [ "$path" = "$_ex" ]; then
                _keep=0
            fi
        done
        if [ "$_keep" -eq 1 ]; then
            _KEPT+=("$path")
        fi
    done
    STAGED=(${_KEPT[@]+"${_KEPT[@]}"})
fi

if [ ${#STAGED[@]} -eq 0 ]; then
    echo "vault-commit.sh: nothing to commit (clean tree on main)" >&2
    exit 0
fi

# `owns_one_of`, the rule this block compares staged paths against, is defined once up
# with the other shared helper (the INDEX arm at section 5a calls the same function for
# the same reason, and one reading has to answer both doors).

# Whose writes this commit's contents are. A declared list, when the caller passed
# one with a job name and a pathspec attached, IS the answer and the pathspec gets no
# vote: "under a segment I said I might write" was never authorship, and that
# conflation is the hole #1867 names. With no declared list, ownership is exactly the
# #1070 rule — named on the command line — and with no pathspec either nothing is
# owned, which is the honest description of a pre-flight snapshot.
#
# Deliberate: a declared list changes NOTHING in the no-`--` mode. That mode is the
# sweep, its block already names every path it carries, and over-disclosing there is
# the safe direction — a job that sets the list and forgets the pathspec gets today's
# full block, never a quieter commit.
OWNER_SET=()
OWNERSHIP=scope
if [ ${#DECLARED[@]} -gt 0 ] && [ ${#PATHSPEC[@]} -gt 0 ]; then
    OWNER_SET=(${DECLARED[@]+"${DECLARED[@]}"})
    OWNERSHIP=declared
else
    OWNER_SET=(${PATHSPEC[@]+"${PATHSPEC[@]}"})
fi

# Everything staged that the caller cannot show it wrote is state this commit is
# taking responsibility for without having authored it.
UNATTRIBUTED=()
for path in ${STAGED[@]+"${STAGED[@]}"}; do
    if ! owns_one_of "$path" ${OWNER_SET[@]+"${OWNER_SET[@]}"}; then
        UNATTRIBUTED+=("$path")
    fi
done

# `-m` twice is deliberate: git separates the paragraphs with a blank line, so the
# subject stays what `git log --oneline` shows while the block is what
# `git log --format=%B` and `git show` show. The list goes to stderr in the same
# shape because a job cannot read its own commit body from where it is running, and
# #1070 makes the invoking job copy that list into its run record.
MSG_ARGS=(-m "$MSG")
if [ ${#UNATTRIBUTED[@]} -gt 0 ]; then
    COUNT=${#UNATTRIBUTED[@]}
    if [ "$OWNERSHIP" = declared ]; then
        # Say which rule named it: a reader of a commit body cannot see whether the
        # caller declared anything, and the #1070 wording below would read to one as
        # "no pathspec was given". With the list unset both sentences stay exactly as
        # #1070 wrote them, byte for byte — tests/test_vault_commit_attribution.py
        # pins them, because a job's run record quotes this prose and a rewording
        # would be a change to eight call sites' output under an innocent item.
        BODY_SUFFIX="not on this job's declared write list (LLOYD_JOB_WRITES)"
        ERR_SUFFIX="not on this job's declared write list (LLOYD_JOB_WRITES)"
    else
        BODY_SUFFIX="that this invocation did not name as its own writes"
        ERR_SUFFIX="that this invocation did not name"
    fi
    BLOCK="unattributed dirty state: ${COUNT} path(s) in this commit ${BODY_SUFFIX}. The committing job is not necessarily the writer of these lines; a path-scoped invocation ('-- <path>…') is what makes a commit's message mean its authorship."
    REPORT="vault-commit.sh: unattributed dirty state: ${COUNT} path(s) this commit carries ${ERR_SUFFIX} — copy this exact list into the job's run record:"
    for path in "${UNATTRIBUTED[@]}"; do
        BLOCK+=$'\n    '"$path"
        REPORT+=$'\n    '"$path"
    done
    MSG_ARGS+=(-m "$BLOCK")
fi

# Pre-flight review rung (#1127): name every autonomy task-status transition in
# the STAGED tree before this commit certifies it. A flip into `draft`/`paused`
# stops a task dispatching with no other trace — commit 6f657fa9 carried #68
# (every-15min) into `draft` under a message certifying three prose files, and
# the task ran nothing for ~30 h. Read only the index, so the finding does not
# depend on which job is committing. REPORT ONLY: a job claiming its own task
# (`up_next` -> `in_progress`) is a legitimate write, so nothing here blocks.
RUNG="$SCRIPT_DIR/autonomy_status_findings.py"
if [ ! -f "$RUNG" ]; then
    echo "vault-commit.sh: autonomy-status CHECK SKIPPED (missing $RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: autonomy-status CHECK SKIPPED (no python interpreter)" >&2
else
    "$PY" "$RUNG" --repo "$VAULT" || echo "vault-commit.sh: autonomy-status rung exited nonzero; committing anyway" >&2
fi

# Second pre-flight rung (#1969): name every repo path a staged skill or task
# edit ADDS that the checkout does not have. Two suite nodes read the live vault
# and go red on main for exactly that, and the writers are nightly jobs whose
# prose a vault-side rule cannot bind — `~/lloyd/.t` was removed by hand on
# 2026-09-30 and re-added by the next knowledge write. REPORT ONLY, like the rung
# above: this wrapper also commits other writers' state, so a refusal here would
# let one job's sentence block every later job's snapshot.
PATH_RUNG="$SCRIPT_DIR/skill_path_findings.py"
if [ ! -f "$PATH_RUNG" ]; then
    echo "vault-commit.sh: skill-path CHECK SKIPPED (missing $PATH_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: skill-path CHECK SKIPPED (no python interpreter)" >&2
else
    "$PY" "$PATH_RUNG" --repo "$VAULT" || echo "vault-commit.sh: skill-path rung exited nonzero; committing anyway" >&2
fi

# Third pre-flight rung (#2381): name every whole-file witness in
# `tests/fixtures/*_witness_*.md` for a staged `skills/` or `knowledge/` path, with
# both sides' byte and newline counts. A `live_vault` node byte-compares such a pair
# (`tests/test_memory_ledger_bound.py`), and vault `e45a6b6c` — one appended bullet
# in a nightly knowledge write — left that node red until the NEXT morning's #83
# pre-flight ran it, because nothing on the writer's side said the file it appended
# to was frozen. REPORT ONLY, like the two rungs above, and deliberately so: the
# byte pin exists to make a re-freeze a reviewed act, so the committing job is told
# to file a draft, never to re-freeze it itself. Silence is the normal answer — an
# ordinary commit stages no witnessed file. Prints to stdout, because #1070 makes
# the unattributed path list the last thing on stderr and its nodes pin that tail.
WITNESS_RUNG="$SCRIPT_DIR/witness_fixture_findings.py"
if [ ! -f "$WITNESS_RUNG" ]; then
    echo "vault-commit.sh: witness CHECK SKIPPED (missing $WITNESS_RUNG)" >&2
elif [ -z "$PY" ]; then
    echo "vault-commit.sh: witness CHECK SKIPPED (no python interpreter)" >&2
else
    "$PY" "$WITNESS_RUNG" --repo "$VAULT" || echo "vault-commit.sh: witness rung exited nonzero; committing anyway" >&2
fi

# ── the sha this commit lands on top of, published BEFORE the commit (#5098) ──
#
# The chain's loaded-memory shrink instrument (`skills/nightly-reflection-signals`)
# compares each curated file's live line count against its count at the HEAD *before*
# the commit that may have shrunk it. It can only answer if something hands it that sha,
# and nothing here ever did: the wrapper's only emitted sha was `COMMITTED_SHA` below —
# captured AFTER `git commit`, and only on the unattributed path, so a clean commit
# printed no sha at all. A job that ran this wrapper and then the loop therefore bound
# the POST-commit HEAD by default, `git show HEAD:f | wc -l` equalled the live count for
# every file, and the loop printed no `REFUSE:` line: an `ok` measuring nothing, on the
# one class it exists to catch — a silently reverted or overwritten `lloyd/MEMORY.md`
# inside a sweep commit, which is the shape of `0860640e`. The three vacuous `N/0`
# readings that finally got the wrapper to publish this were only broken because that
# one run typed its own `PRE=$(git rev-parse HEAD)`; an instrument that is green unless
# somebody remembers a second command is not an instrument.
#
# The token sits at COLUMN 0 and is deliberately NOT prefixed `vault-commit.sh:`,
# because what a job greps is the literal `^PRE_COMMIT_SHA=<40 hex>$` and this file's
# other stderr lines are read as the #1070 report set — reprefixed, they would be a
# change to eight call sites' output under an innocent item. It goes out UNCONDITIONALLY
# and BEFORE the commit: unconditionally because a shrink is invisible to attribution,
# so this cannot ride inside the `UNATTRIBUTED` branch the way `COMMITTED_SHA` does;
# before the commit because #1070 makes that list stderr's tail, and it still is.
#
# The 40-hex guard is a rule, not decoration. `rev-parse` prints the literal word `HEAD`
# and exits 128 when there is no commit to name, and substituting that word — or the
# moving ref itself — is the defect #2488 already removed for the post-flight check
# below. So the token is either 40 hex or absent: silence is a finding the caller can
# see (its loop then reports itself as NOT RUN), where `HEAD` would be a false ok.
PRE_COMMIT_SHA="$(git -C "$VAULT" rev-parse HEAD 2>/dev/null || true)"
if [[ "$PRE_COMMIT_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'PRE_COMMIT_SHA=%s\n' "$PRE_COMMIT_SHA" >&2
fi

# The `-c` overrides go BEFORE the subcommand: after it, git parses `-c` as
# `git commit -c` (reuse the message and open an editor) and refuses the whole
# command with "options '-m' and '-c' cannot be used together" — the same trap
# `git log -1 -g` is. The message and `--trailer` are commit options, so they stay
# after, and git appends the trailer to the end of the whole message — so the
# unattributed block sits between the subject and `Job:`, and both survive.
if [ ${#STRAND_EXCLUDE[@]} -gt 0 ]; then
    # #4382: commit from a scratch copy of the index with the foreign loaded files reset
    # to HEAD, so they are absent from this commit while the REAL index keeps them
    # staged. The scratch index lives in the vault's own git dir and is removed after.
    STRAND_INDEX="$(git rev-parse --git-path index).vault-commit-$$"
    cp "$(git rev-parse --git-path index)" "$STRAND_INDEX"
    GIT_INDEX_FILE="$STRAND_INDEX" git reset -q -- "${STRAND_EXCLUDE[@]}"
    set +e
    GIT_INDEX_FILE="$STRAND_INDEX" git "${GIT_ARGS[@]+"${GIT_ARGS[@]}"}" commit "${MSG_ARGS[@]}" "${TRAILER_ARGS[@]+"${TRAILER_ARGS[@]}"}"
    STRAND_COMMIT_RC=$?
    set -e
    rm -f "$STRAND_INDEX"
    if [ "$STRAND_COMMIT_RC" -ne 0 ]; then
        exit "$STRAND_COMMIT_RC"
    fi
else
git "${GIT_ARGS[@]+"${GIT_ARGS[@]}"}" commit "${MSG_ARGS[@]}" "${TRAILER_ARGS[@]+"${TRAILER_ARGS[@]}"}"
fi

# ── the loaded-memory post-flight check, as a command (#2184) ──────────────
#
# Emitted AFTER the commit, and only if it succeeded (#2488). The command names the
# commit it is about, and a check addressed to `HEAD` names whatever HEAD is when a
# reader gets around to running it — which is how today's run records read:
# `memory/vault-maintenance/2026-10-09.md` quotes the HEAD-addressed line and then
# reports a figure "for `7c58a8bd`" and "for `2eaec21a`", so the quoted command no
# longer reproduces the number beside it, and one record has already hand-minted its
# own `--pretty=format: <sha>` variant of this line to get that figure
# (`2026-10-08.md:367`) — the drift #2184 owed ruling #4 exists to prevent. Emitting
# here is also the only point where a sha exists: the `printf` used to sit ~70 lines
# BEFORE the only `git commit` in this file, and pinning by message subject is unsound
# because the same subject commits twice a day (`6e04fdca` and `e171f4f5`, both
# "autonomy-data-pipeline: 2026-10-07"). Under `set -e` a failed commit aborts the
# script at that line, so nothing here prints a check naming a commit that was never
# created.
#
# The two formatting rules #1070 forces are unchanged by the move, and the move keeps
# them: the command stays at COLUMN 0, because an indented stderr line under the
# unattributed header reads as one of its path entries — to `_paths_in` in
# tests/test_vault_commit_attribution.py and to the run record that copies the block;
# and the `unattributed dirty state:` list stays stderr's TAIL (this block goes before
# it, and `echo "$REPORT"` travelled here with the check for exactly that reason), so
# the tail a job copies verbatim is still the path list and nothing else. The
# witness-fixture rung above prints to stdout for the same reason.
#
# What the command itself is for: #1070 makes a job copy the list above into its run
# record, and #2184 found the records then proving "no MEMORY.md, USER.md or SOUL.md
# path is in this commit" with
#     git show --name-only <sha> | grep -iE 'MEMORY|USER|SOUL'
# That input is the whole commit object — message included — and the message body
# carries the unattributed list just printed plus, almost always, the sentence naming
# those very filenames. The grep was handed the claim it was being used to prove.
# Measured on the vault: a49a256d returns 7 lines, 3 of them message; ca546bac returns
# 3, 1 of them message. Both verdicts were true; the quoted evidence was not
# reproducible. And suppressing the message fixes neither half on its own — with the
# word pattern kept and the message suppressed, memory/audit/writes.jsonl and
# memory/skills-index.md still match on their directory word: ca546bac → 2 lines,
# a49a256d → 4. So emit the reproducible form: message suppressed, the pattern
# anchored to the three filenames the runtime write guard protects
# (app/harness/protected_paths.py:157,224-225), so no path that merely contains one of
# those words can satisfy it, and `|| true` appended because `grep -c` exits 1 on the
# zero this check is looking for and the line exists to be pasted under a caller's
# `set -e`.
if [ ${#UNATTRIBUTED[@]} -gt 0 ]; then
    COMMITTED_SHA="$(git -C "$VAULT" rev-parse HEAD 2>/dev/null || true)"
    # An empty sha means rev-parse could not answer, which is not a reason to say
    # nothing about a commit that did land — and is emphatically not a reason to fall
    # back to `HEAD`, the moving ref this item exists to remove. The list still goes
    # out, because the commit it describes exists either way.
    if [ -n "$COMMITTED_SHA" ]; then
        printf '%s\n' \
            "vault-commit.sh: loaded-memory post-flight check (#2184) — run this and" \
            " record its output. It names THIS commit by sha, so it re-derives the same" \
            " figure days later at any HEAD. It reads only this commit's file list," \
            " never the message body that names this check, and its pattern is anchored" \
            " to the curated filenames, so a path merely containing the word memory" \
            " does not satisfy it. 0 means clear:" >&2
        printf 'git -C "%s" show --name-only --pretty=format: %s | grep -icE %s || true\n' \
            "$VAULT" "$COMMITTED_SHA" "'(^|/)lloyd/(MEMORY|USER|SOUL)\.md'" >&2
    fi

    # the list goes last, so its tail is what a job copies (#1070, and the nodes
    # here that assert stderr's tail is the path list and nothing else)
    echo "$REPORT" >&2
fi
