"""Webhooks, GitHub App auth, and the whole flow: webhook -> queue -> worker ->
review posted on the (fake) GitHub, including crashes, retries and new commits."""

import json
import threading
import time

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from rpcloud import queue
from rpcloud.api import create_app
from rpcloud.cli import build_context, dev_key, pull_request_event
from rpcloud.fake_github import head_sha
from rpcloud.github_app import InstallationTokens, app_jwt, sign, verify_signature
from rpcloud.jobs import review_pull_request
from rpcloud.worker import Worker

from .conftest import SECRET


def deliver(client, event: dict, name="pull_request", secret=SECRET, delivery="d1"):
    body = json.dumps(event).encode()
    return client.post("/webhooks/github", content=body, headers={
        "X-GitHub-Event": name, "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": sign(secret, body), "Content-Type": "application/json"})  # fmt: skip


@pytest.fixture
def api(clean, settings):
    with TestClient(create_app(settings, pool=clean)) as client:
        yield client


# ------------------------------------------------------------------ webhooks


def test_signature_is_checked_before_anything_else(api):
    ok = pull_request_event("acme/shop", 1, 7, "abc")
    assert deliver(api, ok, secret="wrong").status_code == 401
    body = json.dumps(ok).encode()
    assert (
        api.post("/webhooks/github", content=body, headers={"X-GitHub-Event": "pull_request"}).status_code
        == 401
    )
    assert verify_signature("s", b"x", sign("s", b"x")) and not verify_signature("", b"x", sign("", b"x"))


def test_pull_request_events_become_jobs(api, clean):
    r = deliver(api, pull_request_event("acme/shop", 1, 7, "abc"))
    assert r.status_code == 202 and r.json()["outcome"] == "enqueued"
    assert (
        deliver(api, pull_request_event("acme/shop", 1, 7, "abc"), delivery="d2").json()["outcome"]
        == "duplicate"
    )
    assert (
        deliver(api, pull_request_event("acme/shop", 2, 7, "x", draft=True)).json()["outcome"]
        == "skipped_draft"
    )
    assert (
        deliver(api, pull_request_event("acme/shop", 1, 7, "abc", action="labeled")).json()["outcome"]
        == "ignored"
    )
    assert deliver(api, {"zen": "hi"}, name="ping").json()["outcome"] == "pong"
    newer = deliver(api, pull_request_event("acme/shop", 1, 7, "def", action="synchronize")).json()
    assert newer["outcome"] == "enqueued" and newer["superseded"] == 1
    closed = deliver(api, pull_request_event("acme/shop", 1, 7, "def", action="closed")).json()
    assert closed == {"outcome": "closed", "cancelled": 1}
    assert queue.stats(clean)["counts"] == {"cancelled": 2}


def test_installation_events_are_recorded(api, clean):
    deliver(
        api,
        {"action": "created", "installation": {"id": 9, "account": {"login": "acme"}}},
        name="installation",
    )
    with clean.connection() as conn:
        assert conn.execute("SELECT account, active FROM installations WHERE id = 9").fetchone() == {
            "account": "acme", "active": True}  # fmt: skip


def test_admin_endpoints_need_the_token(api):
    assert api.get("/admin/stats").status_code == 401
    assert api.get("/admin/stats", headers={"Authorization": "Bearer admin"}).status_code == 200
    assert api.get("/healthz").json() == {"ok": True} and api.get("/readyz").status_code == 200
    assert "rp_queue_jobs" in api.get("/metrics/").text


# ------------------------------------------------------------------ GitHub App auth


def test_app_jwt_and_installation_token_cache():
    from cryptography.hazmat.primitives import serialization

    pem = dev_key()
    public = serialization.load_pem_private_key(pem.encode(), None).public_key()
    claims = jwt.decode(app_jwt("123", pem, now=1_000_000), public, algorithms=["RS256"],
                        options={"verify_exp": False, "verify_iat": False})  # fmt: skip
    assert claims == {"iss": "123", "iat": 999_940, "exp": 1_000_540}

    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(201, json={"token": "t", "expires_at": "2099-01-01T00:00:00Z"})

    tokens = InstallationTokens("123", pem, "https://api.github.com",
                                client=httpx.Client(base_url="https://x", transport=httpx.MockTransport(handler)))  # fmt: skip
    assert tokens.get(5) == tokens.get(5) == "t" and calls == ["/app/installations/5/access_tokens"]


# ------------------------------------------------------------------ end to end


def reviews(fake_github):
    return httpx.get(f"{fake_github}/_stats").json()


@pytest.fixture
def ctx(settings, clean, fake_github):
    httpx.post(f"{fake_github}/_reset")
    c = build_context(settings)
    yield c
    c.pool.close()


def test_webhook_to_posted_review(api, ctx, fake_github):
    for n in (1, 2, 3):
        deliver(api, pull_request_event("acme/shop", n, 7, head_sha("acme/shop", n)), delivery=f"d{n}")
    worker = Worker(ctx, threads=2)
    for _ in range(3):
        job = queue.claim(ctx.pool, "w", 60)
        assert worker.process(job, "w") == "reviewed"
    stats = reviews(fake_github)
    assert stats["prs_reviewed"] == 3 and stats["reviews_posted"] == 3
    done = queue.get(ctx.pool, 1)
    assert done["status"] == "done" and done["result"]["outcome"] == "reviewed"
    posted = httpx.get(f"{fake_github}/repos/acme/shop/pulls/1/reviews").json()[0]
    assert posted["event"] == "COMMENT" and "reviewpilot-cloud:review:acme/shop#1@" in posted["body"]


def test_a_crash_after_posting_does_not_post_twice(api, ctx, fake_github):
    deliver(api, pull_request_event("acme/shop", 4, 7, head_sha("acme/shop", 4)))
    job = queue.claim(ctx.pool, "crashy", 60)
    ctx.worker = "crashy"
    review_pull_request(ctx, job)  # posts... then the worker "dies" before complete()
    with ctx.pool.connection() as conn:
        conn.execute("UPDATE jobs SET locked_until = now() - interval '1 second'")
    queue.reap(ctx.pool)
    retry = queue.claim(ctx.pool, "healthy", 60)
    assert Worker(ctx).process(retry, "healthy") == "reviewed"
    assert reviews(fake_github)["reviews_posted"] == 1


def test_stale_commit_is_not_reviewed(api, ctx, fake_github):
    deliver(api, pull_request_event("acme/shop", 5, 7, "an-old-sha"))
    job = queue.claim(ctx.pool, "w", 60)
    assert Worker(ctx).process(job, "w") == "skipped"
    assert queue.get(ctx.pool, job["id"])["result"]["reason"] == "the pull request has a newer commit"
    assert reviews(fake_github)["reviews_posted"] == 0


def test_github_errors_are_retried_then_succeed(api, ctx, fake_github, monkeypatch):
    deliver(api, pull_request_event("acme/shop", 6, 7, head_sha("acme/shop", 6)))
    from rpcloud import jobs

    real = jobs.github
    failures = {"left": 1}

    def flaky(api_url, token):
        if failures["left"]:
            failures["left"] -= 1
            raise httpx.ConnectError("connection reset")
        return real(api_url, token)

    monkeypatch.setattr(jobs, "github", flaky)
    worker = Worker(ctx)
    assert worker.process(queue.claim(ctx.pool, "w", 60), "w") == "retry"
    time.sleep(0.05)  # backoff (tiny in tests)
    assert worker.process(queue.claim(ctx.pool, "w", 60), "w") == "reviewed"


def test_missing_pull_request_is_a_permanent_failure(api, ctx, fake_github, monkeypatch):
    deliver(api, pull_request_event("acme/shop", 7, 7, head_sha("acme/shop", 7)))
    from rpcloud import jobs

    def gone(api_url, token):
        req = httpx.Request("GET", f"{api_url}/repos/acme/shop/pulls/7")
        raise httpx.HTTPStatusError("not found", request=req, response=httpx.Response(404, request=req))

    gh = jobs.github(ctx.settings.github_api_url, "t")
    monkeypatch.setattr(gh, "pull_request", lambda *a: gone(ctx.settings.github_api_url, "t"))
    monkeypatch.setattr(jobs, "github", lambda *a: gh)
    job = queue.claim(ctx.pool, "w", 60)
    assert Worker(ctx).process(job, "w") == "dead"
    assert queue.get(ctx.pool, job["id"])["attempts"] == 1


def test_daily_limit_protects_the_budget(api, ctx, fake_github):
    ctx.settings.daily_reviews_per_installation = 1
    for n in (8, 9):
        deliver(api, pull_request_event("acme/shop", n, 7, head_sha("acme/shop", n)), delivery=f"x{n}")
    worker = Worker(ctx)
    outcomes = [worker.process(queue.claim(ctx.pool, "w", 60), "w") for _ in range(2)]
    assert outcomes == ["reviewed", "skipped"]


def test_worker_stops_gracefully_after_finishing_its_job(api, ctx, fake_github):
    ctx.settings.fake_llm_seconds = 0.6
    deliver(api, pull_request_event("acme/shop", 10, 7, head_sha("acme/shop", 10)))
    worker = Worker(ctx, threads=1)
    t = threading.Thread(target=worker.loop, args=("w",))
    t.start()
    time.sleep(0.3)  # the job is now running
    worker.request_stop()
    t.join(timeout=5)
    assert not t.is_alive()
    assert queue.get(ctx.pool, 1)["status"] == "done" and reviews(fake_github)["reviews_posted"] == 1


def test_idempotent_requests_are_retried_but_posts_are_not():
    from rpcloud.http_retry import RetryTransport

    seen = []

    def handler(request):
        seen.append(request.method)
        return httpx.Response(502 if len(seen) < 3 else 200)

    transport = RetryTransport(httpx.MockTransport(handler), sleep=lambda s: None)
    client = httpx.Client(transport=transport, base_url="https://x")
    assert client.get("/a").status_code == 200 and seen == ["GET", "GET", "GET"]
    seen.clear()
    assert client.post("/repos/o/r/pulls/1/reviews").status_code == 502 and seen == ["POST"]
    seen.clear()

    def down(request):
        seen.append(request.method)
        raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        httpx.Client(transport=RetryTransport(httpx.MockTransport(down), sleep=lambda s: None)).get(
            "https://x/a"
        )
    assert seen == ["GET", "GET", "GET"]
