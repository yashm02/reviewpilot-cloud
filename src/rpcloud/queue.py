"""A durable job queue on Postgres.

Why Postgres and not Redis/RabbitMQ/SQS: one less system to run, jobs are
rows you can query, and enqueueing can share a transaction with other writes.
`SELECT ... FOR UPDATE SKIP LOCKED` lets many workers pull jobs at once without
blocking each other or getting the same job. It comfortably handles thousands
of jobs a minute, far beyond what LLM-bound reviews need. Past that, a broker
(Pub/Sub, SQS) would be the next step.

Guarantees:
  * at-least-once: a job is retried until it succeeds or reaches max_attempts;
    so job handlers must be idempotent (a review checks before posting);
  * leases: a running job belongs to a worker until `locked_until`; a worker
    that dies or hangs loses it, and `reap()` puts the job back in the queue;
  * retries back off exponentially with jitter; then the job is `dead`
    (a dead-letter state an operator can inspect and requeue);
  * de-duplication: a `dedupe_key` (e.g. repo#pr@sha) is enqueued at most once,
    so GitHub's webhook redeliveries do not create duplicate reviews;
  * superseding: a new commit cancels queued jobs for older commits of the same
    pull request (`supersede_key`), so we never review stale code;
  * fairness: at most `per_group_limit` running jobs per tenant (installation).
    The check is not atomic across workers, so it is a soft limit that can be
    exceeded by at most (workers - 1) for a moment.
"""

import json
import random
from typing import Any

from psycopg_pool import ConnectionPool

TERMINAL = ("done", "cancelled", "dead")


def enqueue(
    pool: ConnectionPool,
    kind: str,
    payload: dict,
    *,
    dedupe_key: str | None = None,
    supersede_key: str | None = None,
    group_key: str = "",
    max_attempts: int = 4,
) -> tuple[int | None, int]:
    """Add a job. Returns (job id, or None if it was a duplicate; number of older
    queued jobs it superseded)."""
    with pool.connection() as conn, conn.transaction():
        superseded = 0
        if supersede_key:
            cur = conn.execute(
                """UPDATE jobs SET status = 'cancelled', finished_at = now(),
                          last_error = 'superseded by a newer commit'
                   WHERE supersede_key = %s AND status = 'queued'
                     AND dedupe_key IS DISTINCT FROM %s""",
                (supersede_key, dedupe_key),
            )
            superseded = cur.rowcount
        row = conn.execute(
            """INSERT INTO jobs (kind, payload, dedupe_key, supersede_key, group_key, max_attempts)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
               RETURNING id""",
            (kind, json.dumps(payload), dedupe_key, supersede_key, group_key, max_attempts),
        ).fetchone()
        return (row["id"] if row else None), superseded


def claim(
    pool: ConnectionPool, worker: str, lease_seconds: int, per_group_limit: int = 1_000_000
) -> dict | None:
    """Take the next ready job, or None. The row lock (SKIP LOCKED) means two
    workers never get the same job and never wait for each other."""
    with pool.connection() as conn:
        return conn.execute(
            """UPDATE jobs
               SET status = 'running', attempts = attempts + 1, locked_by = %(w)s,
                   locked_until = now() + make_interval(secs => %(lease)s),
                   started_at = COALESCE(started_at, now())
               WHERE id = (
                   SELECT j.id FROM jobs j
                   WHERE j.status = 'queued' AND j.run_after <= now()
                     AND (SELECT count(*) FROM jobs r
                          WHERE r.status = 'running' AND r.group_key = j.group_key) < %(limit)s
                   ORDER BY j.run_after, j.id
                   FOR UPDATE SKIP LOCKED
                   LIMIT 1)
               RETURNING *""",
            {"w": worker, "lease": lease_seconds, "limit": per_group_limit},
        ).fetchone()


def heartbeat(pool: ConnectionPool, job_id: int, worker: str, lease_seconds: int) -> bool:
    """Extend the lease. False means this worker no longer owns the job (it was
    reaped and maybe given to someone else): stop, and do not publish anything."""
    with pool.connection() as conn:
        row = conn.execute(
            """UPDATE jobs SET locked_until = now() + make_interval(secs => %s)
               WHERE id = %s AND locked_by = %s AND status = 'running' RETURNING id""",
            (lease_seconds, job_id, worker),
        ).fetchone()
        return row is not None


def complete(pool: ConnectionPool, job_id: int, worker: str, result: dict) -> bool:
    with pool.connection() as conn:
        row = conn.execute(
            """UPDATE jobs SET status = 'done', finished_at = now(), result = %s,
                      locked_by = NULL, locked_until = NULL, last_error = NULL
               WHERE id = %s AND locked_by = %s AND status = 'running' RETURNING id""",
            (json.dumps(result), job_id, worker),
        ).fetchone()
        return row is not None


def backoff_seconds(attempts: int, base: float, cap: float = 3600.0) -> float:
    """Exponential backoff with jitter: base, 2·base, 4·base... (±50%), capped.
    Jitter spreads retries out, so a failing dependency is not hit by every
    job at the same moment when it comes back (the thundering herd)."""
    return min(cap, base * 2 ** max(0, attempts - 1)) * random.uniform(0.5, 1.5)


def fail(
    pool: ConnectionPool,
    job: dict,
    worker: str,
    error: str,
    *,
    retryable: bool = True,
    base_seconds: float = 30.0,
) -> str:
    """Record a failure. Returns the new status: 'queued' (will retry) or 'dead'."""
    retry = retryable and job["attempts"] < job["max_attempts"]
    delay = backoff_seconds(job["attempts"], base_seconds) if retry else 0
    with pool.connection() as conn:
        row = conn.execute(
            """UPDATE jobs
               SET status = %(status)s, last_error = %(error)s, locked_by = NULL,
                   locked_until = NULL,
                   run_after = now() + make_interval(secs => %(delay)s),
                   finished_at = CASE WHEN %(status)s = 'dead' THEN now() END
               WHERE id = %(id)s AND locked_by = %(w)s AND status = 'running'
               RETURNING status""",
            {"status": "queued" if retry else "dead", "error": error[:2000], "delay": delay,
             "id": job["id"], "w": worker},
        ).fetchone()  # fmt: skip
        return row["status"] if row else "lost"


def reap(pool: ConnectionPool) -> list[dict]:
    """Return expired leases to the queue (or to `dead` if out of attempts).
    Any process may call this; running it twice is harmless."""
    with pool.connection() as conn:
        return conn.execute(
            """UPDATE jobs
               SET status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'queued' END,
                   finished_at = CASE WHEN attempts >= max_attempts THEN now() END,
                   locked_by = NULL, locked_until = NULL, run_after = now(),
                   last_error = 'lease expired: the worker died, hung or lost its connection'
               WHERE status = 'running' AND locked_until < now()
               RETURNING id, status""",
        ).fetchall()


def is_superseded(pool: ConnectionPool, job: dict) -> bool:
    """True if a newer job exists for the same pull request (a newer commit)."""
    if not job.get("supersede_key"):
        return False
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT 1 FROM jobs WHERE supersede_key = %s AND id > %s
                 AND status IN ('queued', 'running', 'done') LIMIT 1""",
            (job["supersede_key"], job["id"]),
        ).fetchone()
        return row is not None


def done_today(pool: ConnectionPool, group_key: str) -> int:
    with pool.connection() as conn:
        row = conn.execute(
            """SELECT count(*) AS n FROM jobs WHERE group_key = %s AND status = 'done'
                 AND finished_at >= date_trunc('day', now())
                 AND COALESCE(result->>'outcome', '') = 'reviewed'""",
            (group_key,),
        ).fetchone()
        return row["n"]


def get(pool: ConnectionPool, job_id: int) -> dict | None:
    with pool.connection() as conn:
        return conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()


def requeue(pool: ConnectionPool, job_id: int) -> bool:
    """Operator action: give a dead job a fresh set of attempts."""
    with pool.connection() as conn:
        row = conn.execute(
            """UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(),
                      finished_at = NULL, last_error = NULL
               WHERE id = %s AND status = 'dead' RETURNING id""",
            (job_id,),
        ).fetchone()
        return row is not None


def stats(pool: ConnectionPool) -> dict[str, Any]:
    with pool.connection() as conn:
        counts = {
            r["status"]: r["n"]
            for r in conn.execute("SELECT status, count(*) AS n FROM jobs GROUP BY status")
        }
        oldest = conn.execute(
            """SELECT COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0) AS age
               FROM jobs WHERE status = 'queued' AND run_after <= now()"""
        ).fetchone()["age"]
    return {"counts": counts, "oldest_ready_seconds": float(oldest)}
