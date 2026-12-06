"""Postgres connection pool and schema.

The schema is applied at start-up and is idempotent (CREATE ... IF NOT EXISTS), so
every process can call `migrate()` safely; an advisory lock stops two processes
from running it at the same moment.
"""

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id             BIGSERIAL PRIMARY KEY,
    kind           TEXT        NOT NULL,
    payload        JSONB       NOT NULL,
    dedupe_key     TEXT,                     -- same key = same work: enqueued once
    supersede_key  TEXT,                     -- e.g. owner/repo#12: a newer job replaces queued ones
    group_key      TEXT        NOT NULL DEFAULT '',  -- tenant (GitHub installation), for fairness
    status         TEXT        NOT NULL DEFAULT 'queued',
        -- queued | running | done | cancelled | dead
    attempts       INT         NOT NULL DEFAULT 0,
    max_attempts   INT         NOT NULL DEFAULT 4,
    run_after      TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_by      TEXT,
    locked_until   TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at     TIMESTAMPTZ,
    finished_at    TIMESTAMPTZ,
    last_error     TEXT,
    result         JSONB
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_dedupe ON jobs (dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (run_after, id) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS jobs_running ON jobs (group_key) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS jobs_supersede ON jobs (supersede_key) WHERE supersede_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_finished ON jobs (group_key, finished_at) WHERE status = 'done';

CREATE TABLE IF NOT EXISTS installations (
    id          BIGINT PRIMARY KEY,
    account     TEXT NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT true,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

MIGRATION_LOCK = 7_310_001


def make_pool(url: str, size: int = 10) -> ConnectionPool:
    pool = ConnectionPool(
        url,
        min_size=1,
        max_size=size,
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )
    pool.open(wait=True, timeout=30)
    return pool


def migrate(pool: ConnectionPool) -> None:
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(SCHEMA)
