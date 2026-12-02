#!/bin/bash
# Mac-hosted manual deployment wrapper for `agentos deploy-once`
# (agentos/deploy.py), not the Fly core self-release path. Run from
# tmux session `agents` in the user's login session so provider children
# inherit Keychain access. Land the desired commit on origin/main FIRST --
# deploy-once observes and deploys origin/main, never a local checkout.
set -Eeuo pipefail

trap 'status=$?; echo "deploy: FAILED at line $LINENO (exit $status)" >&2; exit "$status"' ERR

STATE_ROOT=${AGENTOS_DEPLOY_STATE_ROOT:-"$HOME/.local/state/agent-os-v1"}
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

fail() { echo "deploy: $*" >&2; exit 1; }

# This check deliberately precedes every operation: agentos deploy-once
# restarts the live service, and only a login-session shell reaches the
# Keychain-backed provider credentials that restart depends on.
[ -n "${TMUX:-}" ] || fail "refusing outside tmux login-session workflow"
SESSION=$(tmux display-message -p '#S')
[ "$SESSION" = agents ] || fail "refusing tmux session '$SESSION'; expected agents"

PYTHON=$(command -v python3) || fail "python3 not found on PATH"
if [ -f "$STATE_ROOT/postgres.json" ]; then
    export AGENTOS_POSTGRES_CONFIG="${AGENTOS_POSTGRES_CONFIG:-$STATE_ROOT/postgres.json}"
    if [ -x "$STATE_ROOT/postgres-python/bin/python" ]; then
        PYTHON="$STATE_ROOT/postgres-python/bin/python"
    fi
fi

POSTURE_FILE="$SCRIPT_DIR/deploy_posture.env"
[ -f "$POSTURE_FILE" ] || fail "serve posture file not found: $POSTURE_FILE"
# Each checked-in assignment uses ${NAME-default}, so an invoking environment
# value (including an explicitly empty value) wins over the file; export so
# the delegated deploy-once call -- and the service it restarts -- observes
# the resolved posture.
. "$POSTURE_FILE"
AGENTOS_ADMISSION=${AGENTOS_ADMISSION-}
export AGENTOS_ADMISSION AGENTOS_DISABLED_ENGINES AGENTOS_ENGINE_SLOTS AGENTOS_REPO_SLOTS
export AGENTOS_FLY_GATE_IMAGE AGENTOS_FLY_GATE_APP AGENTOS_FLY_GATE_REGION AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK

DEPLOY_CHECKOUT="$STATE_ROOT/deploy-checkout"
cd "$DEPLOY_CHECKOUT" || fail "deploy checkout not available: $DEPLOY_CHECKOUT"

# For this Mac-hosted path, agentos deploy-once owns activation, proof,
# evidence, and rollback: locking, checkout validation, the candidate gate, push
# activation, process replacement, health proof, deploy receipts, and
# rollback all live in agentos/deploy.py. This wrapper only prepares the
# login session and posture, then makes the one canonical delegated call,
# propagating its output and exit status unchanged.
exec "$PYTHON" -B -m agentos deploy-once \
  --repo "$DEPLOY_CHECKOUT" \
  --python "$PYTHON" \
  --state-root "$STATE_ROOT"
