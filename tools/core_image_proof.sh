#!/bin/sh
# Build the core image and prove that it boots its own pieces as the
# non-root user: the supervisor validates its plan, and PostgreSQL 18
# initializes and answers pg_isready. The operator runs this outside the
# sandbox; contained verification has no docker.
#
# Usage: tools/core_image_proof.sh [image tag]
# CORE_IMAGE_PLATFORM selects the platform (default linux/amd64, the Fly
# Machine's). No secret is passed into the container.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
tag="${1:-agentos-core-proof:local}"
platform="${CORE_IMAGE_PLATFORM:-linux/amd64}"

echo "building $tag for $platform"
docker build --platform "$platform" -f "$root/containers/core/Dockerfile" -t "$tag" "$root"

# The entrypoint hands /data to agentos (UID 10001) and drops privileges
# before the command, exactly as on the Machine.
docker run --rm --platform "$platform" "$tag" sh -c '
set -eu
test "$(id -u)" = 10001 || { echo "not the agentos user: $(id -u)"; exit 1; }
python3 -m agentos.core_supervisor --state-root /data --check >/dev/null
echo "supervisor --check passed as $(id -un)"
initdb -D /data/pg-proof -U agentos --auth=trust >/dev/null
# The supervisor'"'"'s own server options, so a setting the image cannot honor
# (a missing preload library) fails here, not at the core'"'"'s boot.
options=$(python3 -c "from agentos.core_supervisor import postgres_options; print(\" \".join(postgres_options()))")
pg_ctl -D /data/pg-proof -o "-k /data -p 5432 -c listen_addresses=127.0.0.1 $options" -w -t 60 -l /data/pg-proof.log start >/dev/null
pg_isready -h 127.0.0.1 -p 5432
psql -h 127.0.0.1 -p 5432 -U agentos -d postgres -Atq -c "CREATE EXTENSION pg_stat_statements" -c "SELECT count(*) >= 0 FROM pg_stat_statements"
pg_ctl -D /data/pg-proof -m fast stop >/dev/null
echo "postgres initdb, the supervisor options, pg_isready and pg_stat_statements passed"
'
echo "CORE_IMAGE_PROOF_OK $tag"
