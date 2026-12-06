"""The queue's guarantees, against a real Postgres."""

import threading

from rpcloud import queue


def add(pool, n=1, group="g", **kw):
    ids = []
    for i in range(n):
        job_id, _ = queue.enqueue(pool, "k", {"i": i}, group_key=group, **kw)
        ids.append(job_id)
    return ids


def test_enqueue_claim_complete_and_dedupe(clean):
    job_id, _ = queue.enqueue(clean, "k", {"x": 1}, dedupe_key="a")
    assert queue.enqueue(clean, "k", {"x": 1}, dedupe_key="a") == (None, 0)  # redelivery
    job = queue.claim(clean, "w1", 60)
    assert job["id"] == job_id and job["status"] == "running" and job["attempts"] == 1
    assert job["payload"] == {"x": 1}
    assert queue.claim(clean, "w2", 60) is None
    assert queue.complete(clean, job_id, "w1", {"ok": True})
    assert queue.get(clean, job_id)["status"] == "done"


def test_concurrent_workers_never_get_the_same_job(clean):
    add(clean, 300)
    got: list[int] = []
    lock = threading.Lock()

    def work(name):
        while (job := queue.claim(clean, name, 60)) is not None:
            with lock:
                got.append(job["id"])
            queue.complete(clean, job["id"], name, {})

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 300 and len(set(got)) == 300


def test_new_commit_supersedes_queued_job(clean):
    old, _ = queue.enqueue(clean, "k", {}, dedupe_key="pr@1", supersede_key="pr")
    new, superseded = queue.enqueue(clean, "k", {}, dedupe_key="pr@2", supersede_key="pr")
    assert superseded == 1 and queue.get(clean, old)["status"] == "cancelled"
    assert queue.is_superseded(clean, queue.get(clean, old))
    assert not queue.is_superseded(clean, queue.get(clean, new))


def test_retries_back_off_then_go_dead(clean):
    [job_id] = add(clean, 1, max_attempts=2)
    job = queue.claim(clean, "w", 60)
    assert queue.fail(clean, job, "w", "boom", base_seconds=0) == "queued"
    job = queue.claim(clean, "w", 60)
    assert job["attempts"] == 2
    assert queue.fail(clean, job, "w", "boom again", base_seconds=0) == "dead"
    dead = queue.get(clean, job_id)
    assert dead["status"] == "dead" and dead["last_error"] == "boom again"
    assert queue.requeue(clean, job_id) and queue.get(clean, job_id)["attempts"] == 0


def test_backoff_grows_and_has_jitter():
    first = [queue.backoff_seconds(1, 10) for _ in range(50)]
    third = [queue.backoff_seconds(3, 10) for _ in range(50)]
    assert all(5 <= x <= 15 for x in first) and all(20 <= x <= 60 for x in third)
    assert len({round(x, 3) for x in first}) > 1
    assert queue.backoff_seconds(30, 10) <= 3600 * 1.5


def test_permanent_failure_skips_retries(clean):
    add(clean, 1, max_attempts=5)
    job = queue.claim(clean, "w", 60)
    assert queue.fail(clean, job, "w", "404", retryable=False) == "dead"


def test_crashed_worker_lease_is_reaped_and_old_owner_cannot_finish(clean):
    [job_id] = add(clean, 1)
    job = queue.claim(clean, "dead-worker", 1)
    with clean.connection() as conn:
        conn.execute("UPDATE jobs SET locked_until = now() - interval '1 second' WHERE id = %s", (job_id,))
    assert [r["id"] for r in queue.reap(clean)] == [job_id]
    again = queue.claim(clean, "healthy-worker", 60)
    assert again["id"] == job_id and again["attempts"] == 2
    assert not queue.heartbeat(clean, job_id, "dead-worker", 60)
    assert not queue.complete(clean, job_id, "dead-worker", {})
    assert queue.complete(clean, job_id, "healthy-worker", {})
    assert job["id"] == job_id


def test_reaped_job_out_of_attempts_goes_dead(clean):
    add(clean, 1, max_attempts=1)
    queue.claim(clean, "w", 1)
    with clean.connection() as conn:
        conn.execute("UPDATE jobs SET locked_until = now() - interval '1 second'")
    assert queue.reap(clean)[0]["status"] == "dead"


def test_per_tenant_limit_keeps_one_customer_from_taking_every_worker(clean):
    add(clean, 3, group="busy")
    add(clean, 1, group="quiet")
    first = queue.claim(clean, "w1", 60, per_group_limit=1)
    second = queue.claim(clean, "w2", 60, per_group_limit=1)
    assert first["group_key"] == "busy" and second["group_key"] == "quiet"
    assert queue.claim(clean, "w3", 60, per_group_limit=1) is None
    queue.complete(clean, first["id"], "w1", {})
    assert queue.claim(clean, "w3", 60, per_group_limit=1)["group_key"] == "busy"


def test_retry_waits_for_run_after(clean):
    add(clean, 1)
    job = queue.claim(clean, "w", 60)
    queue.fail(clean, job, "w", "later", base_seconds=60)
    assert queue.claim(clean, "w", 60) is None
    assert queue.stats(clean)["counts"] == {"queued": 1}


def test_done_today_counts_only_reviews(clean):
    add(clean, 2, group="inst")
    a = queue.claim(clean, "w", 60)
    queue.complete(clean, a["id"], "w", {"outcome": "reviewed"})
    b = queue.claim(clean, "w", 60)
    queue.complete(clean, b["id"], "w", {"outcome": "skipped"})
    assert queue.done_today(clean, "inst") == 1
