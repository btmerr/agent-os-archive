FROM python:3.14-slim-trixie

# Agent OS engine worker: one image for every agentos-exec-<engine> Fly app
# (fly.exec.toml). It holds the six engine CLIs at pinned versions and no
# credential of any kind. Login state lives on the app's volume under
# /data/home; the claude, grok and opencode keys arrive as Fly app secrets at
# run time, and the entrypoint moves each into the run user's 0600 file
# (docs/OPERATIONS.md, "Fly engine workers"). Every download is a
# file checked against a pinned SHA-256: the Fly depot builder has no tty,
# and nothing is piped into a shell. Debian packages come from trixie itself,
# except PostgreSQL 18 (below).
RUN apt-get update \
    && apt-get install -y --no-install-recommends bubblewrap ca-certificates curl fd-find git nftables openssh-client procps ripgrep util-linux xz-utils \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/*

# The PostgreSQL 18 server binaries for check cells, which run from this
# image: a PostgreSQL-backed test module (tests/native_case.py) starts a
# private socket-only cluster as the unprivileged run user. The source and
# major version are the core image's (PGDG trixie-pgdg, postgresql-18). The
# PGDG signing key is the one trixie's own postgresql-common package ships,
# so this step downloads nothing outside apt. No cluster is created or
# started. The binaries stay in /usr/lib/postgresql/18/bin, where
# tests/native_case.py looks. The LABEL declares the server to the core:
# approval reads it at the commit the image's worker-<commit> tag names
# (CELL_POSTGRES_LABEL in agentos/runner/worker_contract.py).
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-common \
    && echo 'create_main_cluster = false' >> /etc/postgresql-common/createcluster.conf \
    && echo 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main' \
       > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-18 postgresql-client-18 \
    && rm -rf /var/lib/apt/lists/* \
    && /usr/lib/postgresql/18/bin/initdb --version | grep -q '(PostgreSQL) 18\.' \
    && test -z "$(pg_lsclusters --no-header)"
LABEL io.agentos.check-cell-postgresql="18"

# Node.js 24 (Krypton, active LTS) for the npm-distributed CLIs. npm installs
# global packages under /usr/local, so every CLI lands on /usr/local/bin, the
# first entry of the adapters' fixed tool PATH.
RUN curl -fsSL https://nodejs.org/dist/v24.21.0/node-v24.21.0-linux-x64.tar.xz -o /tmp/node.tar.xz \
    && echo 'fd8e59d5a511510f6a298afb548f18c7d2b1be404d8b4a27d94fbe49f56cb2d6  /tmp/node.tar.xz' > /tmp/node.sha256 \
    && sha256sum -c /tmp/node.sha256 \
    && install -d /opt/node \
    && tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 --no-same-owner \
    && ln -s /opt/node/bin/node /opt/node/bin/npm /opt/node/bin/npx /usr/local/bin/ \
    && rm /tmp/node.tar.xz /tmp/node.sha256

# claude, codex and opencode at the exact versions the Mac runs on
# 2026-10-07. Each package's postinstall selects its native linux-x64 build.
RUN npm install --global --prefix /usr/local --no-fund --no-audit --no-update-notifier \
        @anthropic-ai/claude-code@2.1.280 @openai/codex@0.160.1 opencode-ai@1.18.3 \
    && npm cache clean --force

# grok, kimi and muse: the vendors' own Linux binaries at pinned versions.
# kimi and muse publish these digests in their release manifests
# (code.kimi.com/kimi-code/binaries/0.27.0/manifest.json, and the muse-stable
# manifest for 1.4.3-R5018.1). x.ai publishes none, so the grok digest was
# measured from the download on 2026-10-07. The vendor installers write into
# HOME and follow "latest", so the binaries are fetched directly instead.
RUN curl -fsSL https://x.ai/cli/grok-1.0.46-linux-x86_64 -o /tmp/grok \
    && curl -fsSL https://code.kimi.com/kimi-code/binaries/0.27.0/kimi-code-linux-x64 -o /tmp/kimi \
    && curl -fsSL 'https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=1.4.3-R5018.1&file=muse-x86-linux' -o /tmp/muse \
    && printf '%s\n' \
       '41626a53292324140b92556b9d42ff5542e3dcd04aff85eafb8689dd4adb44fc  /tmp/grok' \
       'eecbab45bc1b992b648c46387a0972c340fac7d8b2549616f1eacec90e595a31  /tmp/kimi' \
       'e671790882bc88d65edb4ae0f713becf378ebf91011034ab75abebe3592dde4f  /tmp/muse' \
       > /tmp/engines.sha256 \
    && sha256sum -c /tmp/engines.sha256 \
    && install -m 0755 /tmp/grok /tmp/kimi /tmp/muse /usr/local/bin/ \
    && rm /tmp/grok /tmp/kimi /tmp/muse /tmp/engines.sha256

# Prove each pin at build time. The record stays in the image and in the
# build log. The probe HOME is deleted, so no CLI state enters a layer.
# Only stdout counts: codex warns on stderr about a HOME under /tmp.
RUN probe="$(mktemp -d)" \
    && for engine in claude codex grok kimi opencode muse; do \
           printf 'engine-version %s: %s\n' "$engine" "$(cd "$probe" && HOME="$probe" "$engine" --version 2>/dev/null | head -n 1)"; \
       done > /usr/local/share/agentos-engine-versions.txt \
    && rm -rf "$probe" \
    && cat /usr/local/share/agentos-engine-versions.txt \
    && grep -qx 'engine-version claude: 2\.1\.280 (Claude Code)' /usr/local/share/agentos-engine-versions.txt \
    && grep -qx 'engine-version codex: codex-cli 0\.160\.1' /usr/local/share/agentos-engine-versions.txt \
    && grep -Eq '^engine-version grok: grok 1\.0\.46( |$)' /usr/local/share/agentos-engine-versions.txt \
    && grep -qx 'engine-version kimi: 0\.27\.0' /usr/local/share/agentos-engine-versions.txt \
    && grep -qx 'engine-version opencode: 1\.18\.3' /usr/local/share/agentos-engine-versions.txt \
    && grep -q '^engine-version muse: Muse Code 1\.4\.3 (1\.4\.3-R5018\.1)' /usr/local/share/agentos-engine-versions.txt

# Runtime settings only, never a credential. The adapters give each engine
# run its own minimal environment, so these reach the owner's login sessions
# and the health probes, not engine runs. AGENTOS_GROK_BIN points the grok
# adapter at the pinned binary; its default candidates are under HOME.
ENV AGENTOS_VOLUME=/data \
    AGENTOS_GROK_BIN=/usr/local/bin/grok \
    DISABLE_AUTOUPDATER=1 \
    GROK_DISABLE_AUTOUPDATER=1 \
    KIMI_CODE_NO_AUTO_UPDATE=1 \
    OPENCODE_DISABLE_AUTOUPDATE=true \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Only the package and this image's own files enter the image, so a stray
# file in the build context can never be baked in.
WORKDIR /opt/agentos
COPY pyproject.toml ./
COPY agentos ./agentos
COPY containers/worker ./containers/worker
# A regular (not editable) install: `python3 -I -m agentos.runner.remote`
# imports the package from site-packages. The run user's HOME is on the
# volume; the entrypoint creates it. The postgres extra is for check cells,
# which run from this image: a mission's storage tests import psycopg.
#
# The base image ships Python without compiled files, and
# PYTHONDONTWRITEBYTECODE (above) stops any run from writing them. Every
# Python process then compiled the standard library again. A test suite that
# starts many processes ran several times slower here than on a Mac (jq
# trial, 2026-11-29: 218 tests took 825 s in a check cell, 79 s on a Mac).
# Compile the library once, here, readable by every user.
RUN python3 -m pip install --no-cache-dir ".[postgres]" \
    && rm -rf build agentos.egg-info \
    && python3 -m compileall -q /usr/local/lib/python3.14 \
    && useradd --uid 10001 --home-dir /data/home --no-create-home --shell /bin/bash agentos \
    && install -d -m 0700 -o agentos -g agentos /data \
    && chmod 0755 containers/worker/entrypoint.sh
# The entrypoint runs as root only to hand the root-owned volume mount to
# agentos, then drops privileges with setpriv. A USER line cannot do this: a
# non-root process cannot take ownership of the mount. The same script wraps
# commands the core runs on the Machine:
# /opt/agentos/containers/worker/entrypoint.sh <argv>.
ENTRYPOINT ["/opt/agentos/containers/worker/entrypoint.sh"]
CMD ["sleep", "infinity"]
