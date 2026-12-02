# Linux-clean deploy-gate shard image.  The build context must be the detached
# candidate worktree and CANDIDATE_COMMIT must equal that worktree's HEAD.
# Debian 13: agentos/manifest.py needs `git check-attr --source` (git >= 2.40).
FROM debian:13-slim@sha256:d7e12182ce18b85b93007c1dedf31f2d29e01ccf3182cc4017c709b6259bc132

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        ca-certificates curl gnupg git python3 python3-pip nodejs openssh-client \
 && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
        | gpg --dearmor -o /usr/share/keyrings/pgdg.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-18 \
 && rm -rf /var/lib/apt/lists/* /var/log/apt /var/log/dpkg.log

# The project's declared runtime dependencies (pyproject.toml) plus the
# native-backend driver, installed before the candidate copy so the layer
# caches across candidates. PostgreSQL 18 (above, at /usr/lib/postgresql/18/bin)
# lets native unittest modules (tests/native_case.py) start a disposable
# cluster inside the shard exactly as they do on the Mac.
#
# Layer caching is content-addressed by BuildKit: the apt layer and this pip
# layer key on the pinned base digest and these instruction strings (the pins
# are literal here, not read from pyproject.toml), so they are reused for
# every candidate until this file or the base digest changes or the daemon's
# cache is pruned. Only the COPY and synthetic-commit layers below change per
# candidate. Measured 2026-10-03..07: build+push 110-175 s per candidate.
RUN python3 -m pip install --no-cache-dir --break-system-packages \
        "cryptography>=42" "httpx[http2]>=0.27" "webauthn==3.0.1" \
        "psycopg[binary,pool]==3.3.5" "psycopg-pool==3.3.1" "duckdb==1.5.5"

# initdb refuses to run as root: the shard runs as an unprivileged user that
# owns the candidate tree, so disposable clusters can start under /tmp. The
# user and its empty tree come before the candidate so they cache. The tree
# arrives already owned by it: a chown after the copy wrote every file again
# as a second layer, and pushing that copy took about 5 of the 10 minutes a
# landing spent pushing the image (2026-11-26).
RUN useradd --create-home --shell /usr/sbin/nologin gate \
 && install -d -o gate -g gate /candidate

ARG CANDIDATE_COMMIT
LABEL org.opencontainers.image.revision="${CANDIDATE_COMMIT}"
LABEL io.agentos.gate-candidate="${CANDIDATE_COMMIT}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/candidate:/candidate/tests

WORKDIR /candidate
COPY --chown=gate:gate . /candidate
USER gate

# Tests and tools expect /candidate to be a real git repository (rev-parse,
# ls-files, check-attr).  The build context is a detached worktree whose
# .git file cannot resolve here, so bind the copied tree to one synthetic
# commit.  Nothing inside the Machine equates this HEAD with the candidate
# SHA — that binding is the AGENTOS_CANDIDATE_COMMIT env and image label.
RUN rm -f .git \
 && git init -q \
 && git add -A -f \
 && git -c user.email=gate@agentos.invalid -c user.name="Agent OS gate" \
        commit -qm "gate image of candidate ${CANDIDATE_COMMIT}"

# Credentials are runtime transport material.  They are never build args,
# labels, image environment, files, or Machine configuration.
# -P keeps the script directory off sys.path: tools/operator.py must never
# shadow the stdlib operator module inside the interpreter's own imports.
ENTRYPOINT ["python3", "-B", "-P", "tools/test_gate.py"]
