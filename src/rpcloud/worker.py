"""The worker: claim a job, run it, record the outcome. Repeat.

* N threads per process (`worker_threads`), and as many processes or
  containers as you like: they coordinate only through the database.
* A heartbeat thread extends the lease of each running job, so long reviews are
  not reaped, while a crashed worker's jobs come back after `lease_seconds`.
* SIGTERM (deploys, autoscaling) stops claiming new jobs and lets running jobs
  finish: a graceful shutdown. If the platform kills it anyway, the lease
  expires and the job is retried.
"""

import logging
import os
import signal
import socket
import threading
import time
import traceback

from rpcloud import metrics, queue
from rpcloud.jobs import HANDLERS, Context, LostLease, PermanentError
from rpcloud.logs import log

logger = logging.getLogger("rpcloud.worker")


class Worker:
    def __init__(self, ctx: Context, threads: int = 1, name: str | None = None):
        self.ctx = ctx
        self.threads = threads
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self.stop = threading.Event()
        self._last_reap = 0.0
        self._reap_lock = threading.Lock()

    # ------------------------------------------------------------------ loop

    def run(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.request_stop())
        log(logger, "worker started", worker=self.name, threads=self.threads)
        threads = [
            threading.Thread(target=self.loop, args=(f"{self.name}/{i}",), daemon=True)
            for i in range(self.threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        log(logger, "worker stopped", worker=self.name)

    def request_stop(self) -> None:
        if not self.stop.is_set():
            log(logger, "stopping: finishing running jobs, claiming no new ones", worker=self.name)
        self.stop.set()

    def loop(self, worker_id: str) -> None:
        s = self.ctx.settings
        while not self.stop.is_set():
            self.maybe_reap()
            try:
                job = queue.claim(self.ctx.pool, worker_id, s.lease_seconds,
                                  s.per_installation_concurrency)  # fmt: skip
            except Exception:  # noqa: BLE001 - database blip: wait and try again
                log(logger, "claim failed", logging.WARNING, error=traceback.format_exc(limit=2))
                self.stop.wait(5)
                continue
            if job is None:
                self.stop.wait(s.poll_seconds)
                continue
            self.process(job, worker_id)

    def maybe_reap(self, every: float = 15.0) -> None:
        if time.monotonic() - self._last_reap < every or not self._reap_lock.acquire(False):
            return
        try:
            self._last_reap = time.monotonic()
            reaped = queue.reap(self.ctx.pool)
            if reaped:
                metrics.REAPED.inc(len(reaped))
                log(logger, "returned expired jobs to the queue", jobs=[r["id"] for r in reaped])
        except Exception:  # noqa: BLE001
            log(logger, "reap failed", logging.WARNING, error=traceback.format_exc(limit=2))
        finally:
            self._reap_lock.release()

    # ------------------------------------------------------------------ one job

    def process(self, job: dict, worker_id: str) -> str:
        s = self.ctx.settings
        kind = job["kind"]
        if job["attempts"] == 1:
            wait = (job["started_at"] - job["created_at"]).total_seconds()
            metrics.QUEUE_WAIT.labels(kind).observe(max(0.0, wait))
        fields = {
            "job_id": job["id"],
            "kind": kind,
            "attempt": job["attempts"],
            "worker": worker_id,
        }
        log(logger, "job started", **fields)

        done = threading.Event()
        beat = threading.Thread(target=self.heartbeat, args=(job, worker_id, done), daemon=True)
        beat.start()
        ctx = Context(**{**self.ctx.__dict__, "worker": worker_id})
        started = time.perf_counter()
        try:
            handler = HANDLERS[kind]
            result = handler(ctx, job)
            if queue.complete(self.ctx.pool, job["id"], worker_id, result):
                outcome = "reviewed" if result.get("outcome") == "reviewed" else "skipped"
            else:
                outcome = "lost"
            log(logger, "job finished", outcome=outcome, result=result, **fields)
        except LostLease as e:
            outcome = "lost"
            log(logger, "job abandoned", logging.WARNING, reason=str(e), **fields)
        except PermanentError as e:
            queue.fail(self.ctx.pool, job, worker_id, str(e), retryable=False)
            outcome = "dead"
            log(logger, "job failed permanently", logging.ERROR, error=str(e), **fields)
        except Exception as e:  # noqa: BLE001 - every other failure is retried with backoff
            status = queue.fail(self.ctx.pool, job, worker_id, f"{type(e).__name__}: {e}",
                                base_seconds=s.retry_base_seconds)  # fmt: skip
            outcome = "retry" if status == "queued" else status
            log(logger, "job failed", logging.WARNING, error=f"{type(e).__name__}: {e}",
                next=status, **fields)  # fmt: skip
        finally:
            done.set()
            metrics.JOB_SECONDS.labels(kind).observe(time.perf_counter() - started)
        metrics.JOBS_FINISHED.labels(kind, outcome).inc()
        return outcome

    def heartbeat(self, job: dict, worker_id: str, done: threading.Event) -> None:
        lease = self.ctx.settings.lease_seconds
        while not done.wait(max(1.0, lease / 3)):
            try:
                if not queue.heartbeat(self.ctx.pool, job["id"], worker_id, lease):
                    log(logger, "lease lost", logging.WARNING, job_id=job["id"])
                    return
            except Exception:  # noqa: BLE001
                log(logger, "heartbeat failed", logging.WARNING, job_id=job["id"])
