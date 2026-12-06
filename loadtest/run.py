"""Load and chaos experiments against the local stack (compose.loadtest.yaml).

Each experiment: reset, start N workers, fire webhooks, wait for the queue to
drain, then measure from the database (the source of truth, not client timers):
throughput, queue wait, webhook-to-done latency, retries, failures, and from the
fake GitHub: reviews posted and duplicates.

    uv run python loadtest/run.py scaling        # 1, 2, 4, 8 workers
    uv run python loadtest/run.py chaos          # kill a worker mid-run
    uv run python loadtest/run.py flaky          # 10% of GitHub calls fail
    uv run python loadtest/run.py redelivery     # every webhook delivered twice
    uv run python loadtest/run.py all
    uv run python loadtest/run.py smoke          # quick end-to-end check (CI)
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from rpcloud.cli import pull_request_event  # noqa: E402
from rpcloud.fake_github import head_sha  # noqa: E402
from rpcloud.github_app import sign  # noqa: E402

API = "http://localhost:8000/webhooks/github"
FAKE = "http://localhost:8100"
DB = "postgresql://rpcloud:rpcloud@localhost:55433/rpcloud"
SECRET = "loadtest-secret"
COMPOSE = ["docker", "compose", "-f", "compose.yaml", "-f", "compose.loadtest.yaml"]
RESULTS = ROOT / "loadtest" / "results"


def sh(args, env=None):
    subprocess.run(args, cwd=ROOT, check=True, capture_output=True, env={**os.environ, **(env or {})})


def stack(workers: int, **env) -> None:
    """(Re)start the stack with N worker containers and the given settings."""
    env = {k: str(v) for k, v in env.items()}
    # down first: a container killed by the chaos test otherwise blocks recreation
    sh([*COMPOSE, "down", "--remove-orphans", "--timeout", "5"])
    sh(
        [
            *COMPOSE,
            "up",
            "-d",
            "--force-recreate",
            "--scale",
            f"worker={workers}",
            "fake-github",
            "api",
            "worker",
            "db",
            "prometheus",
            "grafana",
        ],
        env,
    )
    for _ in range(60):
        try:
            if httpx.get("http://localhost:8000/readyz", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(1)
    time.sleep(3)  # workers connect


def reset() -> None:
    with psycopg.connect(DB, autocommit=True) as conn:
        conn.execute("TRUNCATE jobs, installations RESTART IDENTITY")
    httpx.post(f"{FAKE}/_reset")


async def fire(prs: int, rate: float, repeat: int = 1, installs: int = 20) -> dict:
    """Send `prs` pull_request webhooks at `rate` per second (each `repeat` times)."""
    latencies, statuses = [], {}
    limits = httpx.Limits(max_connections=100)
    async with httpx.AsyncClient(timeout=30, limits=limits) as client:

        async def one(n: int, copy: int):
            repo = f"acme/repo{n % 50}"
            event = pull_request_event(repo, n, 1 + n % installs, head_sha(repo, n))
            body = json.dumps(event).encode()
            t = time.perf_counter()
            r = await client.post(
                API,
                content=body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": f"lt-{n}-{copy}",
                    "X-Hub-Signature-256": sign(SECRET, body),
                    "Content-Type": "application/json",
                },
            )
            latencies.append(time.perf_counter() - t)
            statuses[r.status_code] = statuses.get(r.status_code, 0) + 1

        tasks = []
        start = time.perf_counter()
        for i in range(prs * repeat):
            n, copy = i % prs + 1, i // prs
            delay = start + i / rate - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.create_task(one(n, copy)))
        await asyncio.gather(*tasks)
    latencies.sort()
    return {
        "sent": prs * repeat,
        "statuses": statuses,
        "api_p50_ms": round(1000 * latencies[len(latencies) // 2], 1),
        "api_p95_ms": round(1000 * latencies[int(len(latencies) * 0.95)], 1),
        "api_p99_ms": round(1000 * latencies[int(len(latencies) * 0.99)], 1),
    }


def wait_drained(timeout: float, on_tick=None) -> float:
    start = time.time()
    while time.time() - start < timeout:
        with psycopg.connect(DB, row_factory=dict_row) as conn:
            left = conn.execute(
                "SELECT count(*) AS n FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchone()["n"]
        if left == 0:
            return time.time() - start
        if on_tick:
            on_tick(time.time() - start)
        time.sleep(1)
    raise TimeoutError("queue did not drain")


def pct(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(len(values) * q))], 2) if values else None


def measure() -> dict:
    with psycopg.connect(DB, row_factory=dict_row) as conn:
        jobs = conn.execute("SELECT * FROM jobs").fetchall()
    done = [j for j in jobs if j["status"] == "done"]
    waits = [(j["started_at"] - j["created_at"]).total_seconds() for j in done]
    e2e = [(j["finished_at"] - j["created_at"]).total_seconds() for j in done]
    span = (
        (max(j["finished_at"] for j in done) - min(j["created_at"] for j in done)).total_seconds()
        if done
        else 0
    )
    gh = httpx.get(f"{FAKE}/_stats").json()
    return {
        "jobs": len(jobs),
        "by_status": {s: sum(j["status"] == s for j in jobs) for s in {j["status"] for j in jobs}},
        "reviewed": sum((j["result"] or {}).get("outcome") == "reviewed" for j in done),
        "retried_jobs": sum(j["attempts"] > 1 for j in jobs),
        "extra_attempts": sum(max(0, j["attempts"] - 1) for j in jobs),
        "throughput_per_min": round(60 * len(done) / span, 1) if span else None,
        "queue_wait_p50_s": pct(waits, 0.5),
        "queue_wait_p95_s": pct(waits, 0.95),
        "e2e_p50_s": pct(e2e, 0.5),
        "e2e_p95_s": pct(e2e, 0.95),
        "e2e_max_s": pct(e2e, 1.0),
        "reviews_posted": gh["reviews_posted"],
        "duplicate_reviews": gh["prs_with_duplicate_reviews"],
        "github_calls": gh["calls"],
        "github_injected_errors": gh["errors"],
    }


def save(name: str, rows: list[dict]) -> None:
    RESULTS.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (RESULTS / f"{name}-{stamp}.json").write_text(json.dumps(rows, indent=2, default=str))
    print(json.dumps(rows, indent=2, default=str))


# ------------------------------------------------------------------ experiments

LLM_SECONDS = 2.0
THREADS = 4


def scaling(prs=400, rate=50):
    rows = []
    for workers in (1, 2, 4, 8):
        stack(workers, FAKE_LLM_SECONDS=LLM_SECONDS, WORKER_THREADS=THREADS)
        reset()
        sent = asyncio.run(fire(prs, rate))
        drain = wait_drained(1800)
        rows.append(
            {
                "workers": workers,
                "threads_per_worker": THREADS,
                "llm_seconds": LLM_SECONDS,
                **sent,
                "drain_s": round(drain, 1),
                **measure(),
            }
        )
        print(rows[-1], flush=True)
    save("scaling", rows)


def chaos(prs=200, rate=50):
    stack(4, FAKE_LLM_SECONDS=LLM_SECONDS, WORKER_THREADS=THREADS, LEASE_SECONDS=20)
    reset()
    asyncio.run(fire(prs, rate))
    killed = []

    def tick(elapsed):
        if not killed and elapsed > 5:
            name = subprocess.run(
                ["docker", "ps", "-q", "-f", "name=reviewpilot-cloud-worker-1"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            subprocess.run(["docker", "kill", name], capture_output=True)
            killed.append(round(elapsed, 1))

    drain = wait_drained(1800, tick)
    row = {
        "experiment": "kill 1 of 4 workers (SIGKILL) mid-run",
        "lease_s": 20,
        "killed_at_s": killed[0] if killed else None,
        "drain_s": round(drain, 1),
        **measure(),
    }
    save("chaos", [row])


def flaky(prs=200, rate=50):
    stack(4, FAKE_LLM_SECONDS=LLM_SECONDS, WORKER_THREADS=THREADS, FAKE_GH_ERROR_RATE=0.1)
    reset()
    asyncio.run(fire(prs, rate))
    drain = wait_drained(1800)
    save(
        "flaky",
        [{"experiment": "10% of GitHub API calls fail with 502", "drain_s": round(drain, 1), **measure()}],
    )


def redelivery(prs=200, rate=50):
    stack(4, FAKE_LLM_SECONDS=LLM_SECONDS, WORKER_THREADS=THREADS)
    reset()
    sent = asyncio.run(fire(prs, rate, repeat=2))
    drain = wait_drained(1800)
    save(
        "redelivery",
        [{"experiment": "every webhook delivered twice", **sent, "drain_s": round(drain, 1), **measure()}],
    )


def smoke(prs=30, rate=15):
    """CI check: the real containers, end to end. Fails loudly on any lost or duplicate review."""
    stack(2, FAKE_LLM_SECONDS=0.5, WORKER_THREADS=2)
    reset()
    asyncio.run(fire(prs, rate))
    wait_drained(300)
    m = measure()
    print(json.dumps(m, indent=2, default=str))
    assert m["reviewed"] == prs, f"expected {prs} reviews, got {m['reviewed']}"
    assert m["reviews_posted"] == prs and m["duplicate_reviews"] == 0, m
    print("smoke test passed")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which == "smoke":
        smoke()
    for name, fn in [("scaling", scaling), ("chaos", chaos), ("flaky", flaky), ("redelivery", redelivery)]:
        if which in (name, "all"):
            fn()
