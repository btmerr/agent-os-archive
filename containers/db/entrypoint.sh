#!/bin/sh
# Database Machine entrypoint. Runs as root only long enough to hand the
# volume to postgres and create the TLS key pair, then drops privileges.
# PostgreSQL refuses to run as root.
set -eu

volume="${AGENTOS_VOLUME:-/data}"
chown postgres:postgres "$volume"
chmod 0700 "$volume"
install -d -m 0700 -o postgres -g postgres "$volume/conf" "$volume/tls"
# A self-signed certificate made once on this Machine; the key never leaves
# the volume. Clients use sslmode=require with SCRAM channel binding
# (agentos/external_postgres.py explains the choice).
if [ ! -s "$volume/tls/server.key" ]; then
    setpriv --reuid=postgres --regid=postgres --init-groups \
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
        -subj "/CN=agentos-db.internal" \
        -keyout "$volume/tls/server.key" -out "$volume/tls/server.crt" 2>/dev/null
    chmod 0600 "$volume/tls/server.key"
fi
cd /opt/agentos-db
exec setpriv --reuid=postgres --regid=postgres --init-groups \
    --inh-caps=-all --no-new-privs "$@"
