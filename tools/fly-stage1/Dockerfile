# Agent OS execution-cell image (Fly Stage 1).
#
# One JobEnvelope runs here, confined by agentos/runner/linux_cell.py: the
# launcher mounts this image's root READ-ONLY, binds the repository snapshot
# read-only at /repo, and exposes only /work, /run/cell, /scratch, and the
# declared empty runtime paths as writable. Namespaces, seccomp, cap-drop,
# no_new_privs, restricted procfs, and cgroup limits all come from the emitted
# OCI runtime specification, never from this file. The runtime drill is
# tools/fly-stage1/attack_checklist.sh; local-container and Fly-staging
# executions of it are owner-authorized post-delivery observations.
#
# Digest-pinned base: debian:12-slim multi-arch index, resolved 2026-08-28
# from the library/debian registry (tag last pushed 2026-08-25). Rebuilds are
# byte-for-byte bound to this digest, not to whatever the tag points at later.
FROM debian:12-slim@sha256:88200866dfff7ea7f5cbcb6ec7c8a701889efe6fe859fe64d6990e4b07ea4171

# Minimal auditable surface: git applies candidate bundles; ca-certificates
# serves TLS to the broker/relay only. No package credentials or apt auth
# material remains in the layer.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      git \
 && rm -rf /var/lib/apt/lists/* /var/log/apt /var/log/dpkg.log \
 # Strip every setuid/setgid bit, then ASSERT zero remain: the build fails
 # if any file in the image could still elevate.
 && find / -xdev -type f \( -perm -4000 -o -perm -2000 \) \
      -exec chmod a-s {} + \
 && remaining="$(find / -xdev -type f \( -perm -4000 -o -perm -2000 \) | head -1)" \
 && test -z "$remaining" \
 # ASSERT no credential-shaped material is baked into the image.
 && creds="$(find / -xdev \( -name '*.token' -o -name 'auth.json' \
      -o -name '.netrc' -o -name 'id_rsa*' -o -name 'credentials*' \
      -o -name 'fly.toml' \) -type f | head -1)" \
 && test -z "$creds"

# Dedicated unprivileged payload user: UID/GID 10001, no login shell, no
# supplementary groups. The trailing assertion pins the empty group list.
RUN groupadd --gid 10001 job \
 && useradd --uid 10001 --gid 10001 --no-create-home \
      --shell /usr/sbin/nologin job \
 && test "$(id -G job)" = "10001" \
 && test "$(id -u job)" = "10001"

# Mount POINTS only. The launcher binds the prepared host roots here; the
# image root itself is mounted read-only, so these stay empty unless bound.
RUN mkdir -p /repo /work /run/cell /scratch /inputs /provider-home /opt/fly-stage1 \
 && chown 10001:10001 /work /run/cell /scratch /provider-home
ENV HOME=/provider-home \
    TMPDIR=/scratch \
    PATH=/usr/local/bin:/usr/bin:/bin

# The drill ships in the image so the SAME digest runs locally and on Fly.
COPY attack_checklist.sh /opt/fly-stage1/attack_checklist.sh
RUN chmod 0555 /opt/fly-stage1/attack_checklist.sh

# NO Fly token, NO model/GitHub credential, NO Docker socket, NO listener,
# NO inbound shell service, NO support tunnel, NO Agent OS durable authority
# path. The image starts exactly one process and exposes no port.

USER 10001:10001
WORKDIR /work

# Exec-form entrypoint: no shell wrapper. Production launches replace the
# args entirely via the emitted OCI specification's process.args.
ENTRYPOINT ["/opt/fly-stage1/attack_checklist.sh"]
