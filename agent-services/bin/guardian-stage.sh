#!/usr/bin/env bash
# Stage the guardian source into its pinned snapshot — but only if it works.
#
# This is what makes "Lloyd may edit the guardian" safe without forbidding it.
# The unit runs the snapshot at ~/.local/state/lloyd-guardian/bin, never the
# repo. Before each start we compile the repo copy and run its own selftest in
# a scratch dir; only if BOTH pass does the snapshot get replaced.
#
# So a SyntaxError (or a selftest-breaking change) Lloyd writes into
# agent-services/guardian/ is simply declined, and the previous known-good
# guardian keeps running. The failure mode is a STALE watchdog, never NO
# watchdog. The unit invokes this with a leading `-` so even a crash here
# cannot prevent the guardian from starting.
#
# Note the ordering dependency: the pinned snapshot must never be replaced by
# a copy that has not proved it can still perform its own preconditions.
#
# "Its own preconditions" means the STAGING profile, not all eight checks. This
# runs as ExecStartPre 2-3 s into the boot, and agent-supervisord.service is
# Type=simple — so lloyd-guardian.service's After=/Wants= buy ordering, not
# readiness, and /tmp/agent-supervisor.sock does not exist yet here. Judging
# supervisord and the health endpoints at this point asked the candidate to
# prove something about the machine's boot order, and refused a healthy
# candidate on both boots of 2026-09-19 (backlog #1302). A REFUSING line from
# here can now only mean the candidate itself is broken: compile, rollback
# target, repo, state dir, vault tripwire, PSI. Whether the stack is answering
# is still judged — daily, by the running guardian, where it can be answered.
set -uo pipefail

SRC="/home/alansrobotlab/lloyd/agent-services/guardian"
DST="$HOME/.local/state/lloyd-guardian/bin"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/guardian-stage.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

log() { echo "guardian-stage: $*" >&2; }

# #5421: a rollback that reverted a guardian-touching commit writes this flag
# (agent-services/guardian/gstate.py: `restage_requested`). The guardian cannot
# restart itself mid-rollback — it is the process doing the reverting — so the
# flag is the handoff to this ExecStartPre. When present, say so in the journal
# so the next reader knows the snapshot was re-staged because of a revert, not
# an ordinary boot. The flag is removed only AFTER a successful stage below.
RESTAGE_FLAG="$HOME/.local/state/lloyd-automod/restage_requested"
if [ -f "$RESTAGE_FLAG" ]; then
    log "restage_requested flag present: $(cat "$RESTAGE_FLAG")"
fi

if [ ! -d "$SRC" ]; then
    log "source dir missing ($SRC) — keeping existing snapshot"
    exit 0
fi

cp "$SRC"/*.py "$STAGE"/ 2>/dev/null || { log "no sources to stage"; exit 0; }

# 1. Does it compile?
if ! /usr/bin/python3 -m compileall -q "$STAGE" >/dev/null 2>&1; then
    log "REFUSING: candidate guardian does not compile — keeping existing snapshot"
    exit 1
fi

# 2. Does it still pass the self-check that a cold boot is able to pass? See
#    the header: the stack-dependent checks are excluded here and judged by the
#    running guardian's daily run instead.
#    The verdict lines are kept and the failing checks go to the journal ahead
#    of the refusal: a REFUSING line that named no check is why neither
#    refusal of 2026-09-10/09-15 could be diagnosed afterwards (#1178). A run
#    that died before printing a verdict is shown by its last lines instead.
if ! selftest_out="$(cd "$STAGE" && /usr/bin/python3 selftest.py --profile staging 2>&1)"; then
    detail="$(printf '%s\n' "$selftest_out" | grep -E '^ *\[FAIL\]' \
              || printf '%s\n' "$selftest_out" | tail -n 5)"
    while IFS= read -r line; do log "selftest: $line"; done <<< "$detail"
    log "REFUSING: candidate guardian failed its stack-independent selftest — keeping existing snapshot"
    exit 1
fi

# 3. Push the voice settings across. Best-effort and last-but-one: the
# guardian speaks in the same cloned voice as voice mode, and config.yaml is
# the single source for that, but the guardian cannot read yaml. Failure here
# leaves speak.py on its built-in defaults, which still sound right — it only
# means a voice CHANGE has not reached the guardian yet.
VENV_PY="/home/alansrobotlab/lloyd/.venvs/lloyd/bin/python"
if [ -x "$VENV_PY" ] && [ -f "$SRC/../bin/sync-voice-config.py" ]; then
    "$VENV_PY" "$SRC/../bin/sync-voice-config.py" || log "voice config sync failed (non-fatal)"
fi

# 4. Promote the snapshot.
mkdir -p "$DST"
rm -f "$DST"/*.py "$DST"/*.pyc 2>/dev/null || true
rm -rf "$DST/__pycache__" 2>/dev/null || true
cp "$STAGE"/*.py "$DST"/
log "staged $(ls -1 "$DST"/*.py | wc -l) modules into $DST"
# The restage_requested flag has done its job: the snapshot was re-staged.
# Remove it only AFTER the copy succeeded, so a failing stage leaves the flag
# in place and the next ExecStartPre tries again.
rm -f "$RESTAGE_FLAG" 2>/dev/null || true
exit 0
