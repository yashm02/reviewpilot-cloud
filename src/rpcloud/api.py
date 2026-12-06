"""HTTP API: GitHub webhooks in, jobs out to the queue.

The webhook handler only verifies, filters and enqueues: one INSERT, a few
milliseconds. The slow work (minutes of LLM time) happens in workers, so
GitHub's 10-second delivery timeout is never at risk and a traffic spike becomes
queue depth instead of failed requests.
"""

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from prometheus_client import REGISTRY, make_asgi_app

from rpcloud import db, github_app, metrics, queue
from rpcloud.config import Settings, get_settings
from rpcloud.logs import log

logger = logging.getLogger("rpcloud.api")

REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


def create_app(settings: Settings | None = None, pool=None) -> FastAPI:
    settings = settings or get_settings()
    state: dict = {"pool": pool}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if state["pool"] is None:
            state["pool"] = db.make_pool(settings.database_url, settings.db_pool_size)
            db.migrate(state["pool"])
            state["owned"] = True
        collector = metrics.QueueCollector(state["pool"])
        try:
            REGISTRY.register(collector)
        except ValueError:
            collector = None  # already registered (tests create several apps)
        yield
        if collector:
            REGISTRY.unregister(collector)
        if state.get("owned"):
            state["pool"].close()

    app = FastAPI(title="ReviewPilot Cloud", lifespan=lifespan)
    app.mount("/metrics", make_asgi_app())

    def pool():
        return state["pool"]

    # ------------------------------------------------------------------ health

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        try:
            with pool().connection() as conn:
                conn.execute("SELECT 1")
        except Exception as e:
            raise HTTPException(503, f"database unavailable: {type(e).__name__}") from e
        return {"ok": True}

    # ------------------------------------------------------------------ webhooks

    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(
        request: Request,
        x_github_event: str = Header(""),
        x_github_delivery: str = Header(""),
        x_hub_signature_256: str | None = Header(None),
    ):
        body = await request.body()
        secret = settings.github_webhook_secret.get_secret_value() if settings.github_webhook_secret else ""
        if not github_app.verify_signature(secret, body, x_hub_signature_256):
            metrics.WEBHOOKS.labels(x_github_event or "unknown", "bad_signature").inc()
            raise HTTPException(401, "invalid signature")
        try:
            event = await request.json()
        except ValueError as e:
            raise HTTPException(400, "body is not JSON") from e
        result = await run_in_threadpool(handle_event, pool(), settings, x_github_event, event)
        metrics.WEBHOOKS.labels(x_github_event, result["outcome"]).inc()
        log(logger, "webhook", event=x_github_event, delivery=x_github_delivery, **result)
        return result

    # ------------------------------------------------------------------ admin

    def require_admin(authorization: str | None):
        token = settings.admin_token.get_secret_value() if settings.admin_token else ""
        if not token or authorization != f"Bearer {token}":
            raise HTTPException(401, "admin token required")

    @app.get("/admin/stats")
    def admin_stats(authorization: str | None = Header(None)):
        require_admin(authorization)
        return queue.stats(pool())

    @app.get("/admin/jobs/{job_id}")
    def admin_job(job_id: int, authorization: str | None = Header(None)):
        require_admin(authorization)
        job = queue.get(pool(), job_id)
        if job is None:
            raise HTTPException(404, "no such job")
        return job

    @app.post("/admin/jobs/{job_id}/requeue")
    def admin_requeue(job_id: int, authorization: str | None = Header(None)):
        require_admin(authorization)
        if not queue.requeue(pool(), job_id):
            raise HTTPException(409, "only dead jobs can be requeued")
        return {"requeued": job_id}

    return app


def handle_event(pool, settings: Settings, event_name: str, event: dict) -> dict:
    """Turn one webhook into queue operations. Returns what happened."""
    if event_name == "ping":
        return {"outcome": "pong"}

    if event_name == "installation":
        inst = event.get("installation") or {}
        active = event.get("action") not in ("deleted", "suspend")
        with pool.connection() as conn:
            conn.execute(
                """INSERT INTO installations (id, account, active) VALUES (%s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET active = EXCLUDED.active,
                       account = EXCLUDED.account, updated_at = now()""",
                (inst.get("id"), (inst.get("account") or {}).get("login", ""), active),
            )
        return {"outcome": "installation_" + str(event.get("action"))}

    if event_name != "pull_request":
        return {"outcome": "ignored"}

    pr = event.get("pull_request") or {}
    repo = event.get("repository") or {}
    full = repo.get("full_name", "")
    number = pr.get("number")
    action = event.get("action")
    supersede = f"{full}#{number}"

    if action == "closed":  # nothing left to review: drop queued work for this PR
        with pool.connection() as conn:
            n = conn.execute(
                """UPDATE jobs SET status = 'cancelled', finished_at = now(),
                          last_error = 'pull request closed'
                   WHERE supersede_key = %s AND status = 'queued'""",
                (supersede,),
            ).rowcount
        return {"outcome": "closed", "cancelled": n}
    if action not in REVIEW_ACTIONS:
        return {"outcome": "ignored"}
    if pr.get("draft"):
        return {"outcome": "skipped_draft"}

    installation = (event.get("installation") or {}).get("id")
    if not installation:
        return {"outcome": "ignored_no_installation"}
    sha = (pr.get("head") or {}).get("sha", "")
    owner, _, name = full.partition("/")
    payload = {
        "installation_id": installation, "owner": owner, "repo": name, "number": number,
        "head_sha": sha, "received_at": time.time(),
    }  # fmt: skip
    job_id, superseded = queue.enqueue(
        pool, "review_pull_request", payload,
        dedupe_key=f"review:{full}#{number}@{sha}", supersede_key=supersede,
        group_key=str(installation), max_attempts=settings.max_attempts,
    )  # fmt: skip
    if superseded:
        metrics.JOBS_SUPERSEDED.inc(superseded)
    if job_id is None:
        metrics.JOBS_DUPLICATE.labels("review_pull_request").inc()
        return {"outcome": "duplicate"}
    metrics.JOBS_ENQUEUED.labels("review_pull_request").inc()
    return {"outcome": "enqueued", "job_id": job_id, "superseded": superseded}
