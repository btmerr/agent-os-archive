FROM python:3.14-slim-trixie

# The Python image is Debian; use PGDG for the pinned server/client major and
# Tailscale's trixie repository for tailscaled (userspace networking, no tun
# device), and GitHub's repository for gh, which delivery uses as the git
# credential helper and for pull requests (GH_TOKEN is a Machine secret). Keys are downloaded to files first and dearmored in batch mode:
# the Fly depot builder has no tty, and `curl | gpg` reported a gpg tty
# failure as a curl write error (first deploy, 2026-10-07).
RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates curl gnupg git lsof nftables procps postgresql-common util-linux \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /tmp/pgdg.asc \
    && gpg --batch --yes --dearmor -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg /tmp/pgdg.asc \
    && rm /tmp/pgdg.asc \
    && echo 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main' \
       > /etc/apt/sources.list.d/pgdg.list \
    && curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg \
       -o /usr/share/keyrings/tailscale-archive-keyring.gpg \
    && echo 'deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian trixie main' \
       > /etc/apt/sources.list.d/tailscale.list \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo 'deb [signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main' \
       > /etc/apt/sources.list.d/github-cli.list \
    && echo 'create_main_cluster = false' >> /etc/postgresql-common/createcluster.conf \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-18 postgresql-client-18 tailscale gh openssh-client postgresql-18-hypopg \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system credential.https://github.com.helper '!gh auth git-credential' \
    && curl -fsSL https://github.com/superfly/flyctl/releases/download/v0.4.115/flyctl_0.4.115_Linux_x86_64.tar.gz \
       -o /tmp/flyctl.tgz \
    && tar -xzf /tmp/flyctl.tgz -C /usr/local/bin flyctl && rm /tmp/flyctl.tgz \
    && ln -s flyctl /usr/local/bin/fly

ENV PATH="/usr/lib/postgresql/18/bin:${PATH}" \
    AGENTOS_VOLUME=/data \
    AGENTOS_STATE_ROOT=/data/agentos \
    AGENTOS_BUILD_STAMP=/opt/agentos/build-stamp.json \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /opt/agentos
COPY . .
# Editable installation retains the watchdog and release tools beside agentos.
# The analytics extra (duckdb) is what the protected proofs that declare
# REQUIRED_EXTRAS import (tools/postgres_analytics_proof.py and friends); the
# core's deploy gate runs them, so the image carries it (red on the core
# 2026-10-13: "Install this checkout's analytics Python extra (duckdb)").
# The base image ships the Python library without bytecode. A process that
# compiled it at run time changed a directory that contained verification was
# hashing, and the check failed as environment_missing_tool (2026-10-29), so
# the library is compiled here, once.
RUN python3 -m pip install --no-cache-dir -e '.[postgres,analytics,browser]' \
    && python3 -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/ms-playwright \
    && python3 -m compileall -q /usr/local/lib/python3.14 \
    && useradd --home-dir /data/home --uid 10001 agentos \
    && printf 'Host 100.*\n  ProxyCommand tailscale --socket /data/agentos/core/tailscaled.sock nc %%h %%p\n' \
       > /etc/ssh/ssh_config.d/tailnet.conf \
    && install -d -m 0700 -o agentos -g agentos /data \
    && chmod 0755 containers/core/entrypoint.sh
# The image has no git checkout, so serve reads its identity from this stamp
# (agentos/server.py _image_build). The deploying tool passes the commit and
# tree of the clean checkout it built from; without them no stamp exists and
# readiness reports git_identity_unavailable.
ARG AGENTOS_BUILD_COMMIT=""
ARG AGENTOS_BUILD_TREE=""
RUN rm -f /opt/agentos/build-stamp.json \
    && if [ -n "$AGENTOS_BUILD_COMMIT" ] && [ -n "$AGENTOS_BUILD_TREE" ]; then \
        printf '{"commit": "%s", "tree": "%s"}\n' "$AGENTOS_BUILD_COMMIT" "$AGENTOS_BUILD_TREE" \
            > /opt/agentos/build-stamp.json; \
    fi
# The entrypoint hands the mounted volume to agentos, then drops privileges
# with setpriv before the command runs. No secret is baked into this image;
# TS_AUTHKEY and AGENTOS_AGENT_TOKEN arrive as Machine secrets.
ENTRYPOINT ["/opt/agentos/containers/core/entrypoint.sh"]
CMD ["python3", "-m", "agentos.core_supervisor"]
