#!/usr/bin/env bash
# The path settings.json names, here and in every consumer repository. The hook
# itself is label_bead_on_skill_invocation.py beside this file: this runs it, and
# its one job of its own is to say so when it cannot, since the module's log
# cannot record the module's absence. Every path exits 0, so a skill always runs.

set -uo pipefail

module="$(dirname "${BASH_SOURCE[0]}")/label_bead_on_skill_invocation.py"
first_argument="${1:-}"

# In the module's tab-separated log shape, with the fields this file cannot know
# left as "-". Stdin is drained first, so the writer of the payload sees no broken
# pipe. --doctor writes nothing and has no payload coming, so it prints instead.
# It trims to the module's LOG_MAX_LINES, which the module cannot do while it cannot run.
report() {
  local common
  echo "[bead-label] $1" >&2
  if [[ "$first_argument" == "--doctor" ]]; then
    echo "bead:       FAILED, $1."
    return 0
  fi
  cat > /dev/null
  common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 0
  [[ -n "$common" ]] || return 0
  printf '%s\t-\t-\t-\tunresolved\tFAILED, %s\tscript=entry-point\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >> "$common/bead-label.log" 2>/dev/null
  tail -n 1000 "$common/bead-label.log" > "$common/bead-label.log.trimming" 2>/dev/null && mv "$common/bead-label.log.trimming" "$common/bead-label.log"
}

if ! command -v python3 >/dev/null 2>&1; then
  report "python3 is not on PATH"
elif [[ ! -f "$module" ]]; then
  report "label_bead_on_skill_invocation.py is missing"
else
  python3 "$module" "$@" || report "python3 exited $? running label_bead_on_skill_invocation.py"
fi

exit 0
