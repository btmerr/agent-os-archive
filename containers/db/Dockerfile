# Agent OS database Machine: PostgreSQL 18 with hypopg and pg_stat_statements,
# run as the non-root postgres user on the /data volume (fly.db.toml).
#
# The base image is the core's (containers/core/Dockerfile): the same Debian
# release and glibc keep text collation identical, which a physical replica
# of the core's cluster requires, and the same PGDG packages keep the server
# binaries and extensions at the core's versions.
FROM python:3.14-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gnupg openssl postgresql-common util-linux \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /tmp/pgdg.asc \
    && gpg --batch --yes --dearmor -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg /tmp/pgdg.asc \
    && rm /tmp/pgdg.asc \
    && echo 'deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main' \
       > /etc/apt/sources.list.d/pgdg.list \
    && echo 'create_main_cluster = false' >> /etc/postgresql-common/createcluster.conf \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-18 postgresql-client-18 postgresql-18-hypopg \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/usr/lib/postgresql/18/bin:${PATH}" \
    PYTHONPATH=/opt/agentos-db \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# Only the server settings, the database commands and what core_supervisor
# imports at load time (tests/test_external_postgres.py checks the list).
WORKDIR /opt/agentos-db
COPY agentos/__init__.py agentos/paths.py agentos/code_swap.py agentos/core_supervisor.py agentos/external_postgres.py agentos/
COPY containers/db/entrypoint.sh /opt/agentos-db/entrypoint.sh
RUN chmod 0755 /opt/agentos-db/entrypoint.sh
ENTRYPOINT ["/opt/agentos-db/entrypoint.sh"]
CMD ["python3", "-B", "-P", "-m", "agentos.external_postgres", "db-serve"]
