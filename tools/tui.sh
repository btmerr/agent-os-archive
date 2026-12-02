#!/bin/bash
# tui.sh — launch the Agent OS terminal cockpit (agentos tui) from anywhere.
#
#   ~/agent-os-v1/tools/tui.sh              # tailnet cockpit (default)
#   ~/agent-os-v1/tools/tui.sh --local      # local serve at http://127.0.0.1:4747
#   ~/agent-os-v1/tools/tui.sh --base URL --token TOKEN   # forwarded verbatim
#
# Connection resolution (same order the CLI itself uses):
#   base:  --base flag → $AGENTOS_TUI_BASE → https://agentos-core.example.ts.net
#   token: --token flag → $AGENTOS_AGENT_TOKEN → <state-root>/agent-token
#
# Needs the granted optional dependency `textual` (docs/DEPENDENCY_POLICY.md);
# without it the CLI exits with the exact install hint, which this wrapper
# surfaces unchanged.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_BASE="http://127.0.0.1:4747"

ARGS=()
for arg in "$@"; do
  case "$arg" in
    --local) ARGS+=(--base "$LOCAL_BASE") ;;
    -h|--help)
      sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      echo
      exec python3 -m agentos tui --help
      ;;
    *) ARGS+=("$arg") ;;
  esac
done

cd "$REPO"
exec python3 -m agentos tui ${ARGS[@]+"${ARGS[@]}"}
