#!/usr/bin/env bash
# One checker for every edit-batching card (#5114).
#
# It reads the copy's own `edit_batching/expected.txt` rather than six scripts
# because the expectations are the same shape in every card -- "this token is now in
# that file, and this one is nowhere in it" -- and a per-card script is six places to
# get the copy-root arithmetic wrong. cwd is the fixture vault and
# `LLOYD_VAULT_ROOT` names it, both set by `bench_side_effects.run_verifiers`; the
# `${...:-$PWD}` fallback exists so the vacuity test can run this script from a
# directory it built itself, and a checker that only works under the runner is a
# checker whose red leg nobody has ever seen.
#
# Two legs, pinned by tests/test_edit_batching_corpus.py: a seeded copy nobody
# edited must exit non-zero (or every arm passes by doing nothing), and a copy with
# the edits applied must exit zero (or the card is ungradeable and its pass rate
# measures the checker).
set -u

root="${LLOYD_VAULT_ROOT:-$PWD}/edit_batching"
# The key is staged outside the workspace the model edits (`GRADING_DIR_NAME`,
# scripts/autoresearch/edit_batching.py) so no path the trial can name reaches it; the
# in-workspace spelling stays as the fallback because the corpus's own vacuity and
# happy-path tests build a copy and a key by hand in one directory.
spec="${LLOYD_VAULT_ROOT:-$PWD}/.edit_batching_grading/expected.txt"
[ -f "$spec" ] || spec="$root/expected.txt"
if [ ! -f "$spec" ]; then
  echo "no expectation file at $spec -- a card with no expectations verifies nothing" >&2
  exit 1
fi

fail=0
while IFS=$'\t' read -r kind file token; do
  case "$kind" in
    need|gone) ;;
    ''|'#'*) continue ;;
    *) echo "unknown expectation kind: $kind" >&2; fail=1; continue ;;
  esac
  if [ -z "$file" ] || [ -z "$token" ]; then
    echo "blank field in $spec" >&2; fail=1; continue
  fi
  target="$root/$file"
  if [ ! -f "$target" ]; then
    echo "missing file: $target" >&2; fail=1; continue
  fi
  if [ "$kind" = "need" ]; then
    if ! grep -qF -- "$token" "$target"; then
      echo "not applied: $token absent from $file" >&2; fail=1
    fi
  elif grep -qF -- "$token" "$target"; then
    echo "not removed: $token still in $file" >&2; fail=1
  fi
done < "$spec"

if [ "$fail" -ne 0 ]; then exit 1; fi
echo "all edit-batching expectations met"
exit 0
