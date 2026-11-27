#!/usr/bin/env bash
# Run the portable bead-label hook and preserve Beads prompt context refresh.
#
# Codex runs one command per event group, and two behaviors need the prompt:
# the `bd` context refresh, and the portable bead-labeling hook. This script
# is that one command.

set -uo pipefail

# The event name comes from argv, because .codex/hooks.json already knows it
# at wiring time. Reading it out of the payload instead put `jq` in charge of
# whether the context refresh runs at all: no `jq`, empty event, no branch
# taken, exit 0. The refresh never needed `jq` before, and a machine without
# it would have lost a working behavior in silence. The payload parse stays as
# the fallback for a caller that passes no argument.
payload="$(cat)"
event="${1:-}"
[[ -n "$event" ]] ||
  event="$(printf '%s' "$payload" | jq -r '.hook_event_name // empty' 2>/dev/null || true)"

# The label script is the one beside this runner. The workbench repository has
# it in scripts/, and install_label_bead_on_skill_invocation.sh --agent codex
# puts a copy in .codex/scripts/ next to this file. This runner never runs the
# copy under .claude/scripts/, which exists for Claude Code alone.
resolve_label_hook() {
  local script_dir sibling
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || return 1
  sibling="$script_dir/label_bead_on_skill_invocation.sh"
  [[ -x "$sibling" ]] || return 1
  printf '%s' "$sibling"
}

# A label script this cannot find used to return in silence. That is the exact
# failure the label script's own header records hiding two outages: labeling
# stops, and a broken install looks identical to a working one. So the miss
# goes into that script's own log, in its tab-separated shape, with the fields
# this script cannot know left as "-".
log_missing_label_hook() {
  local common file
  common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 0
  [[ -n "$common" ]] || return 0
  file="$common/bead-label.log"
  printf '%s\t%s\t-\t-\tunresolved\tno-label-script\tscript=codex-runner\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${1:--}" >> "$file" 2>/dev/null || return 0
}

run_label_hook() {
  local hook
  hook="$(resolve_label_hook)" || { log_missing_label_hook "$1"; return 0; }
  printf '%s' "$payload" | TADW_HOOK_CLIENT=codex "$hook" || true
}

run_agent_label_hook() {
  # Acceptance needs a marker before the agent can write its report. A review
  # earns its label only once Codex has actually launched the agent.
  payload="$(printf '%s' "$payload" | python3 -c '
import json
import sys

try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
if not isinstance(payload, dict):
    sys.exit(0)
arguments = payload.get("tool_input")
if not isinstance(arguments, dict):
    sys.exit(0)
agent_type = arguments.get("agent_type")
if not isinstance(agent_type, str) or not agent_type.strip():
    sys.exit(0)
agent_type = agent_type.strip()
is_review = agent_type.endswith("fresh-eyes-reviewer")
if is_review != (payload.get("hook_event_name") == "PostToolUse"):
    sys.exit(0)

prompt = arguments.get("message")
items = arguments.get("items")
if prompt is None and isinstance(items, list):
    prompt = "\n".join(
        item["text"] for item in items
        if isinstance(item, dict) and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )
payload["tool_input"] = {"subagent_type": agent_type, "prompt": prompt}
print(json.dumps(payload))
')" || return 0
  [[ -z "$payload" ]] || run_label_hook "$event"
}

run_prompt_hooks() {
  local context_output="" label_output
  if command -v bd >/dev/null 2>&1; then
    context_output="$(printf '%s' "$payload" | bd codex-hook UserPromptSubmit)" || true
  fi
  label_output="$(run_label_hook UserPromptSubmit)"
  emit_prompt_output "$context_output" "$label_output"
}

emit_prompt_output() {
  local context_output="$1" label_output="$2"
  if [[ -z "$label_output" ]]; then
    [[ -z "$context_output" ]] || printf '%s\n' "$context_output"
    return 0
  fi
  if [[ -z "$context_output" ]]; then
    printf '%s\n' "$label_output"
    return 0
  fi
  # Codex accepts one response document. Merge the two contexts instead of
  # printing adjacent documents or letting one overwrite the claim notice.
  # The label hook already requires python3. Its successful output must not
  # make Beads context depend on jq, which the refresh does not require.
  python3 -c '
import json
import sys

try:
    refresh = json.loads(sys.argv[1])
except json.JSONDecodeError:
    refresh = {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": sys.argv[1]}}
label = json.loads(sys.argv[2])
response = refresh | label
refresh_hook = refresh.get("hookSpecificOutput", {})
label_hook = label.get("hookSpecificOutput", {})
if refresh_hook or label_hook:
    response["hookSpecificOutput"] = refresh_hook | label_hook
    # Codex can shorten long hook context; keep ownership proof in its preview.
    contexts = [label_hook.get("additionalContext"), refresh_hook.get("additionalContext")]
    combined = "\n\n".join(context for context in contexts if context)
    if combined:
        response["hookSpecificOutput"]["additionalContext"] = combined
print(json.dumps(response))
' "$context_output" "$label_output"
}

case "$event" in
  UserPromptSubmit)
    run_prompt_hooks
    ;;
  PreToolUse|PostToolUse)
    run_agent_label_hook
    ;;
  Stop|SubagentStop)
    run_label_hook "$event" >/dev/null
    ;;
esac

exit 0
