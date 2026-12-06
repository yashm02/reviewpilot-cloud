"""The review job: fetch the pull request, run ReviewPilot, post the review.

The queue is at-least-once, so this must be idempotent. Three checks make it so:
  1. the PR's head commit must still be the one the job was created for
     (otherwise a newer commit has its own job);
  2. no newer job for the same PR exists (`is_superseded`);
  3. the review body carries a hidden marker with the job's key, and existing
     reviews are checked for it before posting, so a worker that crashed AFTER
     posting but BEFORE marking the job done does not post twice on retry.
"""

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
from reviewpilot import sources
from reviewpilot.agent import Budget, run_review
from reviewpilot.report import comment_body, to_markdown

from rpcloud import metrics, queue
from rpcloud.http_retry import RetryTransport
from rpcloud.logs import log

logger = logging.getLogger("rpcloud.jobs")

PERMANENT_STATUS = {400, 404, 410, 422}  # retrying will not help


class PermanentError(Exception):
    """A failure retrying cannot fix: the job goes straight to `dead`."""


class LostLease(Exception):
    """This worker no longer owns the job: stop without publishing anything."""


@dataclass
class Context:
    pool: Any
    settings: Any
    tokens: Any  # InstallationTokens
    sandbox: Any
    new_provider: Any  # () -> Provider
    worker: str = ""


def github(api_url: str, token: str) -> sources.GitHub:
    client = httpx.Client(
        base_url=api_url,
        transport=RetryTransport(),
        timeout=60,
        follow_redirects=True,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {token}",
        },
    )
    return sources.GitHub(token, client=client)


def marker(job: dict) -> str:
    return f"<!-- reviewpilot-cloud:{job['dedupe_key']} -->"


def already_posted(gh: sources.GitHub, pr, mark: str) -> str | None:
    r = gh.http.get(f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews",
                    params={"per_page": 100})  # fmt: skip
    r.raise_for_status()
    for review in r.json():
        if mark in (review.get("body") or ""):
            return review.get("html_url", "")
    return None


def review_pull_request(ctx: Context, job: dict) -> dict:
    p = job["payload"]
    s = ctx.settings
    started = time.perf_counter()

    if queue.done_today(ctx.pool, job["group_key"]) >= s.daily_reviews_per_installation:
        return {"outcome": "skipped", "reason": "daily review limit reached for this installation"}

    try:
        token = ctx.tokens.get(p["installation_id"])
        gh = github(s.github_api_url, token)
        pr = gh.pull_request(p["owner"], p["repo"], p["number"])
    except httpx.HTTPStatusError as e:
        if e.response.status_code in PERMANENT_STATUS:
            raise PermanentError(f"GitHub {e.response.status_code}: {e.request.url}") from e
        raise

    if pr.head_sha != p["head_sha"]:
        return {"outcome": "skipped", "reason": "the pull request has a newer commit"}

    ws = gh.workspace(pr)
    try:
        budget = Budget(14, 30, 600)
        result = run_review(ws, ctx.new_provider(), ctx.sandbox, budget, 0.5)
    finally:
        sources.cleanup(ws)
        close = getattr(ctx.sandbox, "close", None)
        if close:
            close()
    if result.status == "error":
        raise RuntimeError(f"review failed: {result.message}")  # e.g. LLM outage: retry later

    for direction, key in (("input", "input_tokens"), ("output", "output_tokens")):
        metrics.LLM_TOKENS.labels(direction).inc(result.usage.get(key, 0))

    # Publishing is the one side effect, so re-check ownership and freshness first.
    if not queue.heartbeat(ctx.pool, job["id"], ctx.worker, s.lease_seconds):
        raise LostLease("lease lost before posting")
    if queue.is_superseded(ctx.pool, job):
        return {"outcome": "skipped", "reason": "superseded by a newer commit"}

    url = None
    if s.post_reviews:
        mark = marker(job)
        url = already_posted(gh, pr, mark)
        if url is None:
            inline, _ = sources.inline_comments(result.review.findings, ws.diff, comment_body)
            url = gh.post_review(pr, f"{to_markdown(result)}\n\n{mark}", inline)
        else:
            log(logger, "review already posted; not posting again", job_id=job["id"], url=url)
    for f in result.review.findings:
        metrics.FINDINGS.labels(f.severity).inc()
    if p.get("received_at"):
        metrics.END_TO_END.observe(max(0.0, time.time() - p["received_at"]))
    return {
        "outcome": "reviewed",
        "url": url,
        "review_status": result.status,
        "findings": len(result.review.findings),
        "tokens": result.usage,
        "turns": result.turns,
        "seconds": round(time.perf_counter() - started, 2),
    }


HANDLERS = {"review_pull_request": review_pull_request}
