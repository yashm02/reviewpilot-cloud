"""Create the GitHub App with one click, using GitHub's app-manifest flow.

    uv run python deploy/gcp/create-github-app.py --webhook-url https://<host>/webhooks/github

1. Serves a page on http://127.0.0.1:8765 that sends the app's settings (name,
   permissions, events, webhook URL) to GitHub.
2. You click "Create GitHub App" on GitHub.
3. GitHub redirects back here with a one-time code; this script exchanges it for
   the app's id, private key and webhook secret, and writes
   deploy/gcp/github-app.pem and the matching lines of deploy/gcp/prod.env.
Nothing is printed except non-secret identifiers.
"""

import argparse
import html
import json
import secrets
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = 8765


def manifest(name: str, webhook_url: str, home: str) -> dict:
    return {
        "name": name,
        "url": home,
        "description": "AI code review for pull requests (ReviewPilot). Posts COMMENT reviews only.",
        "hook_attributes": {"url": webhook_url, "active": True},
        "redirect_url": f"http://127.0.0.1:{PORT}/callback",
        "public": False,
        "default_permissions": {"contents": "read", "pull_requests": "write", "metadata": "read"},
        "default_events": ["pull_request"],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--webhook-url", required=True)
    ap.add_argument("--name", default="ReviewPilot Cloud (yashm02)")
    ap.add_argument("--home", default="https://github.com/yashm02/reviewpilot-cloud")
    args = ap.parse_args()
    state = secrets.token_urlsafe(16)
    data = json.dumps(manifest(args.name, args.webhook_url, args.home))
    done: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body: str, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/":
                self.send(f"""<!doctype html><meta charset="utf-8"><title>Create GitHub App</title>
<body style="font-family:system-ui;max-width:640px;margin:48px auto;padding:0 16px">
<h2>Create the ReviewPilot GitHub App</h2>
<p>Press the button. GitHub shows the app's settings; check the name, then click
<b>Create GitHub App</b>. You'll come back here when it's done.</p>
<form action="https://github.com/settings/apps/new?state={state}" method="post">
<input type="hidden" name="manifest" value="{html.escape(data)}">
<button style="font-size:18px;padding:10px 18px">Continue to GitHub</button></form></body>""")
                return
            if url.path == "/callback":
                q = urllib.parse.parse_qs(url.query)
                if q.get("state", [""])[0] != state or "code" not in q:
                    self.send("Unexpected callback.", 400)
                    return
                req = urllib.request.Request(
                    f"https://api.github.com/app-manifests/{q['code'][0]}/conversions",
                    method="POST", headers={"Accept": "application/vnd.github+json"})  # fmt: skip
                with urllib.request.urlopen(req, timeout=30) as r:
                    app = json.load(r)
                pem = HERE / "github-app.pem"
                pem.write_text(app["pem"])
                pem.chmod(0o600)
                env = HERE / "prod.env"
                lines = env.read_text().splitlines() if env.exists() else []
                values = {"RPCLOUD_GITHUB_APP_ID": str(app["id"]),
                          "RPCLOUD_GITHUB_WEBHOOK_SECRET": app["webhook_secret"]}  # fmt: skip
                kept = [ln for ln in lines if ln.split("=", 1)[0] not in values]
                env.write_text("\n".join(kept + [f"{k}={v}" for k, v in values.items()]) + "\n")
                env.chmod(0o600)
                done.update(id=app["id"], slug=app["slug"], url=app["html_url"])
                self.send(f"""<!doctype html><meta charset="utf-8"><body style="font-family:system-ui;
max-width:640px;margin:48px auto;padding:0 16px"><h2>Done</h2><p>App <b>{html.escape(app['slug'])}</b>
created. You can close this tab and go back to the chat.</p></body>""")
                return
            self.send("not found", 404)

    server = HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Open http://127.0.0.1:{PORT} and click the button.", flush=True)
    while not done:
        server.handle_request()
    print(json.dumps(done), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
