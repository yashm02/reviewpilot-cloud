"""Locust: how many signed webhooks per second can the API accept, and how fast?

    uv run locust -f loadtest/locustfile.py --headless -u 100 -r 20 -t 60s \
        --host http://localhost:8000 --csv loadtest/results/ingest

Each simulated GitHub sends pull_request webhooks for new PR numbers as fast as
it can. The API only verifies, filters and enqueues, so this measures the ingest
path (HTTP + signature + one INSERT), which must stay far below GitHub's 10 s
timeout even while workers are busy.
"""

import itertools
import json
import sys
from pathlib import Path

from locust import HttpUser, constant, task

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from rpcloud.cli import pull_request_event
from rpcloud.fake_github import head_sha
from rpcloud.github_app import sign

SECRET = "loadtest-secret"
COUNTER = itertools.count(100_000)


class GitHub(HttpUser):
    wait_time = constant(0)

    @task
    def pull_request_opened(self):
        n = next(COUNTER)
        repo = f"acme/repo{n % 50}"
        body = json.dumps(pull_request_event(repo, n, 1 + n % 20, head_sha(repo, n))).encode()
        self.client.post("/webhooks/github", data=body, name="POST /webhooks/github", headers={
            "X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"locust-{n}",
            "X-Hub-Signature-256": sign(SECRET, body), "Content-Type": "application/json"})  # fmt: skip
