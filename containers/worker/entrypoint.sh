#!/bin/sh
# Engine worker entrypoint. Runs as root only long enough to hand the mounted
# volume to the agentos user, then drops privileges for the command. Fly
# mounts a volume root-owned. The volume holds one engine's login state under
# /data/home and the run user's TMPDIR. This script never reads a credential
# itself: the Python step below moves this engine's Fly app secret, if it has
# one, into the run user's credential file (mode 0600), removes every engine
# secret from the environment, and then runs the setpriv command.
set -eu

case "${AGENTOS_EXEC_ENGINE:-}" in
    claude|codex|grok|kimi|opencode|muse) ;;
    *)
        echo "entrypoint: AGENTOS_EXEC_ENGINE must name one engine (got '${AGENTOS_EXEC_ENGINE:-}')" >&2
        exit 64
        ;;
esac

volume="${AGENTOS_VOLUME:-/data}"
chown agentos:agentos "$volume"
chmod 0700 "$volume"
install -d -m 0700 -o agentos -g agentos "$volume/home" "$volume/tmp"
export HOME="$volume/home" USER=agentos LOGNAME=agentos
# Engine scratch stays on the volume, not the rootfs.
export TMPDIR="$volume/tmp"

exec python3 -I -B -m agentos.runner.engine_credentials -- \
    setpriv --reuid=agentos --regid=agentos --init-groups \
    --inh-caps=-all --no-new-privs "$@"
