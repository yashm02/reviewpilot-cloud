"""Prometheus metrics. The four golden signals for a queue-based service:
traffic (webhooks, jobs), errors (failed/dead jobs), latency (queue wait, job
duration, end-to-end) and saturation (queue depth, oldest waiting job)."""

from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector

WEBHOOKS = Counter("rp_webhooks_total", "Webhook deliveries received", ["event", "outcome"])
JOBS_ENQUEUED = Counter("rp_jobs_enqueued_total", "Jobs added to the queue", ["kind"])
JOBS_DUPLICATE = Counter("rp_jobs_duplicate_total", "Enqueues skipped as duplicates", ["kind"])
JOBS_SUPERSEDED = Counter("rp_jobs_superseded_total", "Queued jobs cancelled by a newer commit")
JOBS_FINISHED = Counter(
    "rp_jobs_finished_total", "Job attempts finished, by result", ["kind", "result"]
)  # result: reviewed | skipped | retry | dead | lost
JOB_SECONDS = Histogram(
    "rp_job_duration_seconds", "Time a worker spent on one attempt", ["kind"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200),
)  # fmt: skip
QUEUE_WAIT = Histogram(
    "rp_job_queue_wait_seconds", "Time from enqueue to the first attempt starting", ["kind"],
    buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800),
)  # fmt: skip
END_TO_END = Histogram(
    "rp_review_end_to_end_seconds", "Webhook received to review posted",
    buckets=(1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 3600),
)  # fmt: skip
LLM_TOKENS = Counter("rp_llm_tokens_total", "LLM tokens used by reviews", ["direction"])
FINDINGS = Counter("rp_review_findings_total", "Findings posted", ["severity"])
REAPED = Counter("rp_jobs_reaped_total", "Expired leases returned to the queue")


class QueueCollector(Collector):
    """Queue depth by status and the age of the oldest ready job, read from the
    database at scrape time (so it is right even with many API replicas)."""

    def __init__(self, pool):
        self.pool = pool

    def collect(self):
        from rpcloud import queue

        try:
            s = queue.stats(self.pool)
        except Exception:  # noqa: BLE001 - a scrape must not crash the app
            return
        depth = GaugeMetricFamily("rp_queue_jobs", "Jobs by status", labels=["status"])
        for status in ("queued", "running", "done", "cancelled", "dead"):
            depth.add_metric([status], s["counts"].get(status, 0))
        yield depth
        yield GaugeMetricFamily(
            "rp_queue_oldest_ready_seconds", "Age of the oldest job waiting to run",
            value=s["oldest_ready_seconds"],
        )  # fmt: skip
