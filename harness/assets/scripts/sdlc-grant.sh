#!/usr/bin/env bash
# Human-only overrides for the SDLC guard (agents are blocked from running this).
# Run from the repository on the sdlc/* branch in question.
#   scripts/sdlc-grant.sh attempt <task>            one more developer attempt (task: 2.1, regression, fix, patch)
#   scripts/sdlc-grant.sh rework                    one more review round
#   scripts/sdlc-grant.sh accept-critic "<reason>"  accept the critic's findings at HEAD as not blocking
#   scripts/sdlc-grant.sh status                    show the guard's record for this branch
set -euo pipefail
root=$(git rev-parse --show-toplevel)
common=$(git rev-parse --git-common-dir)
case "$common" in /*) ;; *) common="$root/$common" ;; esac
branch=$(git rev-parse --abbrev-ref HEAD)
case "$branch" in sdlc/*) ;; *) echo "not on an sdlc/* branch ($branch)" >&2; exit 1 ;; esac
dir="$common/sdlc-guard/$(printf '%s' "$branch" | sed 's/[^A-Za-z0-9_.-]\{1,\}/__/g')"
mkdir -p "$dir"
case "${1:-}" in
  attempt)       [ -n "${2:-}" ] || { echo "usage: $0 attempt <task>" >&2; exit 2; }
                 echo "attempt:$2" >> "$dir/grants"; echo "granted one more attempt for $2 on $branch" ;;
  rework)        echo "rework" >> "$dir/grants"; echo "granted one more review round on $branch" ;;
  accept-critic) [ -n "${2:-}" ] || { echo "usage: $0 accept-critic \"<reason>\"" >&2; exit 2; }
                 echo "$(git rev-parse HEAD) $2" >> "$dir/critic-accepted"; echo "critic findings at HEAD accepted: $2" ;;
  status)        for f in ledger.json grants critic-accepted; do [ -f "$dir/$f" ] && { echo "== $f"; cat "$dir/$f"; echo; }; done; true ;;
  *)             sed -n '2,8p' "$0"; exit 2 ;;
esac
