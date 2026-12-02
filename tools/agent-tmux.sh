#!/bin/bash
# agent-tmux.sh — one persistent tmux session holding every agent CLI, so
# logins and long-running work survive disconnects. Run it again anytime:
# it reconciles the session to the desired window set and attaches when
# run interactively.
#
#   ~/agent-os-v1/tools/agent-tmux.sh          # create/reconcile/attach
#   tmux attach -t agents                      # attach from any later shell
#   (from phone, once Remote Login is on:  ssh jammy → tmux attach -t agents)
#
# Required windows:
#   claude   — interactive claude CLI (do /login HERE; the session, and
#              therefore the keychain-authorized process, never dies)
#   codex    — interactive codex CLI
#   grok     — interactive grok CLI (pinned 0.2.93 build)
#   serve    — live tail of the Agent OS server log
#   shell    — spare shell in ~/agent-os-v1
#
# Each window drops back to a shell if its CLI exits — nothing goes dead.
# Rerunning never touches a window that already exists (whether this
# script made it earlier or a person created it by hand) and never
# disturbs any other window in the session.

set -euo pipefail

SESSION="agents"
REPO="$HOME/agent-os-v1"
TMUX="$(command -v tmux || echo /opt/homebrew/bin/tmux)"

if ! command -v "$TMUX" >/dev/null 2>&1; then
  echo "tmux not found — install with: brew install tmux" >&2
  exit 1
fi

window_exists() {
  "$TMUX" list-windows -t "$SESSION" -F '#{window_name}' 2>/dev/null \
    | grep -Fqx "$1"
}

# Create window "$1" (working dir $REPO) and, if "$2" is given, send it as
# the window's startup command -- but only when this call is the one that
# creates the window; a window that already exists is left untouched.
ensure_window() {
  local name="$1" cmd="${2:-}"
  if window_exists "$name"; then
    return
  fi
  "$TMUX" new-window -t "$SESSION" -n "$name" -c "$REPO"
  if [ -n "$cmd" ]; then
    "$TMUX" send-keys -t "$SESSION:$name" "$cmd" C-m
  fi
}

# Ensure the session exists first. new-session must create a first window,
# so it takes claude; ensure_window's claude call below then sees that
# window already there and leaves it alone.
if ! "$TMUX" has-session -t "$SESSION" 2>/dev/null; then
  "$TMUX" new-session -d -s "$SESSION" -n claude -c "$REPO"
  "$TMUX" send-keys   -t "$SESSION:claude" "claude" C-m
fi

# Reconcile each required window by name.
ensure_window claude "claude"
ensure_window codex "codex"
ensure_window grok "$HOME/.grok/downloads/grok-macos-aarch64"
ensure_window serve "tail -f /tmp/agentos-serve.log"
ensure_window shell

"$TMUX" select-window -t "$SESSION:claude"

# Attach when run from a real terminal; stay detached when scripted.
if [ -t 0 ]; then
  exec "$TMUX" attach -t "$SESSION"
else
  echo "tmux session '$SESSION' ready (detached). Attach: tmux attach -t $SESSION"
fi
