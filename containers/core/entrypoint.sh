#!/bin/sh
# Core image entrypoint. Runs as root only long enough to hand the mounted
# volume to the agentos user, then drops privileges for the supervisor.
# Fly mounts a volume root-owned; PostgreSQL refuses to run as root.
set -eu

volume="${AGENTOS_VOLUME:-/data}"
chown agentos:agentos "$volume"
chmod 0700 "$volume"
# Restore copies the checkpoint and verified data under TMPDIR before the
# state root exists; keep that traffic on the volume, not the rootfs.
install -d -m 0700 -o agentos -g agentos "$volume/tmp"
export TMPDIR="$volume/tmp"
# Report cache and per-report files share one volume directory, so an
# unchanged report is a hard link, not a 1 GB copy. Never a memory file
# system: that starved the core's memory (2026-10-11).
install -d -m 0700 -o agentos -g agentos "$volume/reports"
export AGENTOS_REPORT_ROOT="$volume/reports"
# Give gh (git's credential helper, with GH_TOKEN) its own config directory,
# and give the supervisor and Fly CLI a volume-backed writable HOME before
# dropping to agentos.
install -d -m 0700 -o agentos -g agentos "$volume/gh" "$volume/home"
export GH_CONFIG_DIR="$volume/gh"
export HOME="$volume/home"
# A checkpoint uploaded over `fly ssh sftp` arrives root-owned.
if [ -d "$volume/restore" ]; then
    chown -R agentos:agentos "$volume/restore"
fi
# A root Python run that imported agentos (service umask 077, scrubbed child
# environment) leaves root-only stdlib bytecode the gate cannot read as
# agentos, and every candidate's smoke lane fails. Root exists only here, so
# make such files readable before dropping privileges.
find /usr/local/lib/python3* -type f -name '*.pyc' ! -perm -o+r \
    -exec chmod a+r '{}' + 2>/dev/null || true

exec setpriv --reuid=agentos --regid=agentos --init-groups \
    --inh-caps=-all --no-new-privs "$@"
