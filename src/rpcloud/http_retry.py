"""Retry idempotent HTTP calls at the request level.

A review makes ~10 GitHub calls. If each fails 10% of the time, a whole attempt
fails ~65% of the time (1 - 0.9^10), and job-level retries alone still lose work
(measured: 10 of 200 reviews dead). Retrying the individual safe request a
couple of times with a short backoff turns a flaky dependency into a slightly
slower one. Only idempotent requests are retried here (GET/HEAD, and creating an
installation token, which is harmless to repeat). Posting a review is NOT: if
the response is lost after GitHub accepted it, a blind retry would post twice;
that case is left to the job-level retry, which checks for the review first.
"""

import random
import time

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}


class RetryTransport(httpx.BaseTransport):
    """Wraps another transport (default: the normal HTTP one)."""

    def __init__(self, inner: httpx.BaseTransport | None = None, attempts: int = 3, base: float = 0.2,
                 sleep=time.sleep):  # fmt: skip
        self.inner = inner or httpx.HTTPTransport()
        self.attempts = attempts
        self.base = base
        self.sleep = sleep

    @staticmethod
    def retryable(request: httpx.Request) -> bool:
        return request.method in ("GET", "HEAD") or request.url.path.endswith("/access_tokens")

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.retryable(request):
            return self.inner.handle_request(request)
        for attempt in range(self.attempts):
            last = attempt == self.attempts - 1
            try:
                response = self.inner.handle_request(request)
            except httpx.TransportError:
                if last:
                    raise
            else:
                if response.status_code not in RETRY_STATUS or last:
                    return response
                response.close()
            self.sleep(self.base * 2**attempt * random.uniform(0.5, 1.5))
        raise AssertionError("unreachable")

    def close(self) -> None:
        self.inner.close()
