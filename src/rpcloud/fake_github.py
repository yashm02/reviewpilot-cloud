"""A fake GitHub API, for load tests, chaos tests and CI.

It answers exactly the calls the service makes: installation tokens, pull
request metadata, the diff, the code tarball, owner instructions (always "not
found"), listing and posting reviews. Every pull request is the same small
Python change, and its head commit is derived from the repo and PR number, so a
load generator can build matching webhooks without talking to it.

Knobs (environment): FAKE_GH_LATENCY_MS adds latency to every call, and
FAKE_GH_ERROR_RATE makes that fraction of calls fail with a 502 (to exercise
retries).
"""

import asyncio
import hashlib
import io
import os
import random
import tarfile
import threading
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, HTTPException, Request, Response

CODE = {
    "calc.py": "def average(prices):\n    return sum(prices) / len(prices)\n",
    "test_calc.py": "from calc import average\n\n\ndef test_average():\n    assert average([2, 4]) == 3\n",
}
DIFF = (
    "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
    "@@ -1,4 +1,2 @@\n def average(prices):\n-    if not prices:\n-        return 0\n"
    "     return sum(prices) / len(prices)\n"
)


def head_sha(repo: str, number: int) -> str:
    return hashlib.sha1(f"{repo}#{number}".encode()).hexdigest()


def _tarball(top: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in CODE.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def create_app() -> FastAPI:
    app = FastAPI(title="fake GitHub")
    latency = float(os.environ.get("FAKE_GH_LATENCY_MS", "0")) / 1000
    error_rate = float(os.environ.get("FAKE_GH_ERROR_RATE", "0"))
    reviews: dict[str, list[dict]] = {}
    lock = threading.Lock()
    counters = {"calls": 0, "errors": 0}

    @app.middleware("http")
    async def chaos(request: Request, call_next):
        counters["calls"] += 1
        if latency:
            await asyncio.sleep(latency)  # a slow API, without blocking the event loop
        if error_rate and not request.url.path.startswith("/_") and random.random() < error_rate:
            counters["errors"] += 1
            return Response("injected failure", status_code=502)
        return await call_next(request)

    @app.post("/app/installations/{installation}/access_tokens", status_code=201)
    def token(installation: int, request: Request):
        if not request.headers.get("authorization", "").startswith("Bearer "):
            raise HTTPException(401)
        expires = datetime.now(UTC) + timedelta(hours=1)
        return {"token": f"fake-token-{installation}", "expires_at": expires.isoformat()}

    @app.get("/repos/{owner}/{repo}/pulls/{number}")
    def pull(owner: str, repo: str, number: int, request: Request):
        if request.headers.get("accept") == "application/vnd.github.diff":
            return Response(DIFF, media_type="text/plain")
        sha = head_sha(f"{owner}/{repo}", number)
        return {"number": number, "title": f"Simplify average (#{number})", "body": "",
                "head": {"sha": sha}, "base": {"sha": "0" * 40}}  # fmt: skip

    @app.get("/repos/{owner}/{repo}/tarball/{ref}")
    def tarball(owner: str, repo: str, ref: str):
        return Response(_tarball(f"{owner}-{repo}-{ref[:7]}"), media_type="application/gzip")

    @app.get("/repos/{owner}/{repo}/contents/{path:path}")
    def contents(owner: str, repo: str, path: str):
        raise HTTPException(404)

    @app.get("/repos/{owner}/{repo}/pulls/{number}/reviews")
    def list_reviews(owner: str, repo: str, number: int):
        return reviews.get(f"{owner}/{repo}#{number}", [])

    @app.post("/repos/{owner}/{repo}/pulls/{number}/reviews")
    async def post_review(owner: str, repo: str, number: int, request: Request):
        body = await request.json()
        key = f"{owner}/{repo}#{number}"
        with lock:
            items = reviews.setdefault(key, [])
            review = {"id": len(items) + 1, "body": body.get("body", ""),
                      "event": body.get("event"), "comments": len(body.get("comments", [])),
                      "html_url": f"https://github.example/{key}#review-{len(items) + 1}"}  # fmt: skip
            items.append(review)
        return review

    @app.get("/_stats")
    def stats():
        with lock:
            per_pr = [len(v) for v in reviews.values()]
        return {"prs_reviewed": len(per_pr), "reviews_posted": sum(per_pr),
                "prs_with_duplicate_reviews": sum(1 for n in per_pr if n > 1), **counters}  # fmt: skip

    @app.post("/_reset")
    def reset():
        with lock:
            reviews.clear()
            counters.update(calls=0, errors=0)
        return {"ok": True}

    return app
