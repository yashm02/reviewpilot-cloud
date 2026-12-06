"""Experiments on Kubernetes (the local kind cluster from deploy/k8s, with KEDA).

Same measurements as loadtest/run.py (from the database and the fake GitHub), plus the
worker replica count over time, sampled every second.

    kind create cluster --name rpcloud --config deploy/k8s/kind.yaml
    kind load docker-image reviewpilot-cloud:dev --name rpcloud
    helm install keda kedacore/keda -n keda --create-namespace --wait
    kubectl apply -k deploy/k8s/overlays/local

    uv run python loadtest/k8s.py smoke       # 30 webhooks -> 30 reviews, no duplicates (CI)
    uv run python loadtest/k8s.py autoscale   # a burst: KEDA scales workers 1 -> 8 and back
    uv run python loadtest/k8s.py kill        # force-delete a worker pod mid-run
    uv run python loadtest/k8s.py rollout     # rolling restart of all workers mid-run
    uv run python loadtest/k8s.py all
"""

import asyncio
import json
import subprocess
import sys
import threading
import time

import psycopg
from run import DB, fire, measure, reset, save, wait_drained

NS = "reviewpilot"
CONTEXT = "kind-rpcloud"


def kubectl(*args: str) -> str:
    cmd = ["kubectl", "--context", CONTEXT, "-n", NS, *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def worker_replicas() -> tuple[int, int]:
    """(desired, ready) replicas of the worker Deployment."""
    out = json.loads(kubectl("get", "deploy", "worker", "-o", "json"))
    return out["spec"].get("replicas", 0), out["status"].get("readyReplicas", 0)


def queue_depth() -> int:
    with psycopg.connect(DB) as conn:
        return conn.execute(
            "SELECT count(*) FROM jobs WHERE status = 'running' OR (status = 'queued' AND run_after <= now())"
        ).fetchone()[0]


class Sampler(threading.Thread):
    """Records (seconds, queue depth, desired replicas, ready replicas) every second."""

    def __init__(self):
        super().__init__(daemon=True)
        self.rows: list[tuple[float, int, int, int]] = []
        self.stop = threading.Event()
        self.t0 = time.time()

    def run(self):
        while not self.stop.is_set():
            try:
                desired, ready = worker_replicas()
                self.rows.append((round(time.time() - self.t0, 1), queue_depth(), desired, ready))
            except Exception:  # noqa: BLE001 - a missed sample is fine
                pass
            self.stop.wait(1)


def wait_for_workers(n: int, timeout: float = 600) -> None:
    """Wait until the worker Deployment is back to n ready replicas (after a scale-down)."""
    start = time.time()
    while time.time() - start < timeout:
        desired, ready = worker_replicas()
        if desired == n and ready == n:
            return
        time.sleep(3)
    raise TimeoutError(f"workers did not settle at {n}")


def check(m: dict, prs: int) -> None:
    assert m["reviewed"] == prs, f"expected {prs} reviews, got {m['reviewed']}"
    assert m["reviews_posted"] == prs and m["duplicate_reviews"] == 0, m


def smoke(prs=30, rate=15):
    reset()
    asyncio.run(fire(prs, rate))
    wait_drained(300)
    m = measure()
    print(json.dumps(m, indent=2, default=str))
    check(m, prs)
    print("k8s smoke test passed")


def burst(prs: int, rate: float, during=None, from_one: bool = False) -> dict:
    """Fire a burst, sample replicas until the queue drains, optionally act mid-run."""
    if from_one:
        wait_for_workers(1)
    reset()
    sampler = Sampler()
    sampler.start()
    t0 = time.time()
    sent = asyncio.run(fire(prs, rate))
    if during:
        during()
    wait_drained(900)
    drain_s = round(time.time() - t0, 1)
    time.sleep(2)
    sampler.stop.set()
    sampler.join()
    m = measure()
    rows = sampler.rows
    first_up = next((r[0] for r in rows if r[2] > 1), None)
    peak = max((r[3] for r in rows), default=0)
    at_peak = next((r[0] for r in rows if r[3] == peak), None)
    return {
        **m,
        "webhooks": sent,
        "drain_seconds": drain_s,
        "first_scale_up_s": first_up,
        "peak_ready_workers": peak,
        "peak_reached_s": at_peak,
        "timeline": rows,
    }


def autoscale(prs=400, rate=50):
    """A burst on one worker: how fast KEDA adds workers, and how many."""
    r = burst(prs, rate, from_one=True)
    check(r, prs)
    save("k8s-autoscale", [r])


def kill(prs=200, rate=50):
    """Force-delete one worker pod (no SIGTERM grace) 15 s into the run."""
    killed = {}

    def act():
        time.sleep(15)
        pods = kubectl("get", "pods", "-l", "app=worker", "-o", "name").split()
        killed["pod"] = pods[0]
        kubectl("delete", pods[0], "--grace-period=0", "--force")

    r = burst(prs, rate, during=lambda: threading.Thread(target=act, daemon=True).start())
    r["killed"] = killed.get("pod")
    check(r, prs)
    save("k8s-kill", [r])


def rollout(prs=200, rate=50):
    """Rolling restart of every worker 10 s into the run (what a deploy does)."""

    def act():
        time.sleep(10)
        kubectl("rollout", "restart", "deploy/worker")

    r = burst(prs, rate, during=lambda: threading.Thread(target=act, daemon=True).start())
    check(r, prs)
    save("k8s-rollout", [r])


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    for name, fn in [("smoke", smoke), ("autoscale", autoscale), ("kill", kill), ("rollout", rollout)]:
        if which in (name, "all"):
            print(f"== {name}", flush=True)
            fn()
