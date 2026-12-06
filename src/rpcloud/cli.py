"""Command line: `rpcloud api | worker | migrate | fake-github | send-webhook`."""

import argparse
import json
import sys

from rpcloud import logs
from rpcloud.config import get_settings


def build_context(settings):
    """Everything a worker needs: database, GitHub auth, reviewer and sandbox."""
    from reviewpilot.sandbox import LocalSandbox

    from rpcloud import db
    from rpcloud.fake_llm import FakeLLM
    from rpcloud.github_app import InstallationTokens
    from rpcloud.jobs import Context

    pool = db.make_pool(settings.database_url, settings.db_pool_size)
    db.migrate(pool)
    key = settings.private_key_pem() or (dev_key() if "api.github.com" not in settings.github_api_url
                                         else "")  # fmt: skip
    if not key:
        sys.exit("RPCLOUD_GITHUB_PRIVATE_KEY is required to talk to GitHub")
    tokens = InstallationTokens(settings.github_app_id or "0", key, settings.github_api_url)
    from reviewpilot.config import get_settings as rp_settings
    from reviewpilot.config import make_provider, make_sandbox

    rps = rp_settings()
    if settings.reviewer == "fake":
        sandbox = (
            make_sandbox(rps) if rps.sandbox == "docker" and settings.fake_llm_run_tests else LocalSandbox()
        )
        return Context(pool, settings, tokens, sandbox,
                       lambda: FakeLLM(settings.fake_llm_seconds, settings.fake_llm_run_tests))  # fmt: skip
    if make_provider(rps) is None:
        sys.exit("no LLM configured: set ANTHROPIC_API_KEY or GEMINI_API_KEY "
                 "(or RPCLOUD_REVIEWER=fake for load tests)")  # fmt: skip
    return Context(pool, settings, tokens, make_sandbox(rps), lambda: make_provider(rps))


def dev_key() -> str:
    """A throwaway RSA key for the fake GitHub, which does not check signatures."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()  # fmt: skip


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="rpcloud")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("api")
    a.add_argument("--host", default="0.0.0.0")
    a.add_argument("--port", type=int, default=8000)
    w = sub.add_parser("worker")
    w.add_argument("--threads", type=int, default=None)
    sub.add_parser("migrate")
    f = sub.add_parser("fake-github")
    f.add_argument("--port", type=int, default=8100)
    s = sub.add_parser("send-webhook", help="send a signed pull_request webhook (for testing)")
    s.add_argument("--url", default="http://localhost:8000/webhooks/github")
    s.add_argument("--repo", default="acme/shop")
    s.add_argument("--number", type=int, default=1)
    s.add_argument("--installation", type=int, default=1)
    s.add_argument("--sha", default=None, help="default: what the fake GitHub reports")
    args = p.parse_args(argv)
    logs.setup()
    settings = get_settings()

    if args.cmd == "api":
        import uvicorn

        from rpcloud.api import create_app

        uvicorn.run(create_app(settings), host=args.host, port=args.port, log_config=None)
    elif args.cmd == "worker":
        from prometheus_client import start_http_server

        from rpcloud.worker import Worker

        start_http_server(settings.metrics_port)
        Worker(build_context(settings), threads=args.threads or settings.worker_threads).run()
    elif args.cmd == "migrate":
        from rpcloud import db

        db.migrate(db.make_pool(settings.database_url, 1))
        print("schema is up to date")
    elif args.cmd == "fake-github":
        import uvicorn

        from rpcloud.fake_github import create_app

        uvicorn.run(create_app(), host="0.0.0.0", port=args.port, log_config=None)
    elif args.cmd == "send-webhook":
        import httpx

        from rpcloud.fake_github import head_sha
        from rpcloud.github_app import sign

        sha = args.sha or head_sha(args.repo, args.number)
        body = json.dumps(pull_request_event(args.repo, args.number, args.installation, sha)).encode()
        secret = settings.github_webhook_secret.get_secret_value() if settings.github_webhook_secret else ""
        r = httpx.post(args.url, content=body, headers={
            "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"test-{args.number}",
            "X-Hub-Signature-256": sign(secret, body), "Content-Type": "application/json"})  # fmt: skip
        print(r.status_code, r.text)
    return 0


def pull_request_event(repo: str, number: int, installation: int, sha: str,
                       action: str = "opened", draft: bool = False) -> dict:  # fmt: skip
    return {
        "action": action,
        "installation": {"id": installation},
        "repository": {"full_name": repo},
        "pull_request": {"number": number, "draft": draft, "head": {"sha": sha}},
    }


if __name__ == "__main__":
    sys.exit(main())
