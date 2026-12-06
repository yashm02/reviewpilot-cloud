"""GitHub App authentication and webhook verification.

A GitHub App authenticates in two steps:
  1. a short-lived JWT (10 minutes max), signed with the app's private key (RS256),
     proves "I am app 12345";
  2. the JWT is exchanged for an installation access token (1 hour), which can
     act only on the repositories that installation granted, with only the
     permissions the app asked for (here: read code, write pull-request reviews).
Tokens are cached per installation and refreshed 5 minutes before they expire.

Webhooks are signed: GitHub sends an HMAC-SHA256 of the raw body, keyed with the
webhook secret, in X-Hub-Signature-256. Anything without a valid signature is
rejected before its JSON is even parsed.
"""

import hashlib
import hmac
import threading
import time
from datetime import datetime

import httpx
import jwt

from rpcloud.http_retry import RetryTransport


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))  # constant time


def sign(secret: str, body: bytes) -> str:
    """The header value GitHub would send (used by tests and the load generator)."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def app_jwt(app_id: str, private_key_pem: str, now: float | None = None) -> str:
    now = int(now or time.time())
    # iat 60 s in the past tolerates clock drift between us and GitHub
    claims = {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}
    return jwt.encode(claims, private_key_pem, algorithm="RS256")


class InstallationTokens:
    """Thread-safe cache of installation access tokens."""

    REFRESH_MARGIN = 300

    def __init__(self, app_id: str, private_key_pem: str, api_url: str, client=None):
        self.app_id = app_id
        self.key = private_key_pem
        self.http = client or httpx.Client(base_url=api_url, timeout=30, transport=RetryTransport())
        self._cache: dict[int, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def get(self, installation_id: int) -> str:
        with self._lock:
            hit = self._cache.get(installation_id)
            if hit and hit[1] - self.REFRESH_MARGIN > time.time():
                return hit[0]
            r = self.http.post(
                f"/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {app_jwt(self.app_id, self.key)}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            r.raise_for_status()
            data = r.json()
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
            self._cache[installation_id] = (data["token"], expires.timestamp())
            return data["token"]
