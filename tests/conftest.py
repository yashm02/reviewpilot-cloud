"""Test fixtures: a real Postgres (TEST_DATABASE_URL, default a local container on
port 55432) and a fake GitHub server running in a thread."""

import os
import socket
import threading
import time

import pytest
import uvicorn

from rpcloud import db
from rpcloud.config import Settings
from rpcloud.fake_github import create_app as fake_github_app

DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://rpcloud:rpcloud@localhost:55432/rpcloud")
SECRET = "test-secret"


@pytest.fixture(scope="session")
def pool():
    try:
        p = db.make_pool(DB_URL, 20)
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no test database at {DB_URL}: {e}")
    db.migrate(p)
    yield p
    p.close()


@pytest.fixture
def clean(pool):
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, installations RESTART IDENTITY")
    return pool


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def fake_github():
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(fake_github_app(), host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


@pytest.fixture
def settings(fake_github):
    return Settings(
        database_url=DB_URL, github_api_url=fake_github, github_app_id="1",
        github_webhook_secret=SECRET, admin_token="admin", reviewer="fake",
        fake_llm_seconds=0.02, lease_seconds=60, retry_base_seconds=0.01, poll_seconds=0.05,
        per_installation_concurrency=2,
    )  # fmt: skip
