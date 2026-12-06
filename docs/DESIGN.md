# ReviewPilot Cloud: design

ReviewPilot reviews one pull request on one machine. ReviewPilot Cloud runs it **as a service**: a GitHub App that any repository can install, reviewing every pull request automatically, for many repositories at once, without losing or duplicating work.

## 1. Requirements

| | Requirement | How it is met |
|---|---|---|
| F1 | Review every opened / updated pull request of every installed repository | GitHub App webhooks → job per (repo, PR, commit) |
| F2 | Post the review on the pull request | Installation token → `POST /pulls/{n}/reviews` (COMMENT only) |
| N1 | GitHub's webhook delivery must never time out (10 s) | The API only verifies and enqueues (≈5 ms); workers do the slow part |
| N2 | No lost reviews when a worker crashes or a dependency fails | Durable queue, leases, retries with backoff, dead-letter |
| N3 | No duplicate reviews (redeliveries, retries, crashes) | Dedupe key per commit + a marker checked before posting |
| N4 | No reviews of stale code | Newer commit supersedes queued jobs; head SHA re-checked before posting |
| N5 | Fair to many customers; bounded cost | Per-installation concurrency limit; daily review cap |
| N6 | Scales out | Stateless API and workers; add workers to raise throughput |
| N7 | Observable | Prometheus metrics, Grafana dashboard, alerts, JSON logs |
| N8 | Untrusted code runs safely | ReviewPilot's Docker sandbox (no network, limits, non-root) |

## 2. Architecture

```
GitHub ──webhook (HMAC-signed)──► Caddy (HTTPS) ──► API (FastAPI)
                                                    │ verify signature, filter, INSERT job
                                                    ▼
                                            Postgres  jobs table  ◄── reaper (expired leases)
                                                    ▲ SELECT … FOR UPDATE SKIP LOCKED
              ┌──────────────────────────┬──────────┴───────────┐
           worker 1                   worker 2      …       worker N   (threads × processes × machines)
              │ installation token (JWT → token, cached 55 min)
              │ PR metadata, diff, tarball ◄── GitHub API
              │ ReviewPilot agent loop ◄──► LLM (Claude / Gemini)
              │ tests & linters ──► sandbox container (host Docker)
              └─► POST review (with idempotency marker)

Prometheus ◄── /metrics (API: traffic, queue depth; workers: durations, outcomes, tokens) ──► Grafana, alerts
```

## 3. Key decisions and trade-offs

**Queue on Postgres, not Redis/RabbitMQ/SQS.**
- **For:** one fewer system to operate, back up and secure. Jobs are rows, so "what happened to PR #12?" is one SQL query. Enqueueing can share a transaction with other writes. `FOR UPDATE SKIP LOCKED` gives many workers non-blocking, exclusive claims.
- **Against:** polling (1 s here) instead of push, and every claim is a write. Neither matters at this scale: the measured ceiling was the laptop's CPU, not Postgres.
- **When to switch:** at very high rates, or when consumers in other systems need the same events. Then move to a broker (Pub/Sub, SQS) and keep the jobs table as the record of state.

**At-least-once delivery, with idempotent handlers.**
- Exactly-once delivery isn't achievable across a network. Instead, the side effect is made idempotent: every review carries a hidden marker with the job's key, and the worker checks existing reviews for it before posting.
- The chaos test shows it works: a worker was killed mid-review, its jobs were retried, and no PR got two reviews.

**Leases and heartbeats, not "running forever".**
- A claimed job has `locked_until`. Workers extend it every lease/3 while working.
- If a worker dies (SIGKILL, OOM, a lost VM), the lease expires and the reaper puts the job back in the queue.
- A worker that lost its lease can't complete the job or post: every write checks `locked_by`.

**Two levels of retry.**
- **Request level:** idempotent GitHub calls (GETs, creating a token) are retried up to 3 times within about a second.
- **Job level:** everything else.
- **Found by the flaky-GitHub experiment:** job-level retries alone lost 5% of reviews when 10% of calls failed, because failure compounds across about 10 calls per review.
- **Not retried at request level:** posting a review. If GitHub accepted it but the response was lost, a blind retry would post twice. The job-level retry checks for the marker first.

**Retries: exponential backoff with jitter, then dead-letter.**
- Transient failures (GitHub 5xx, network errors, LLM outages) are retried after base·2^(n−1) seconds, ±50% at random. The randomness stops every failed job retrying at the same instant when a dependency recovers (the thundering herd).
- Permanent failures (404 PR deleted, 422) go straight to `dead`, where an operator can inspect them and requeue (`POST /admin/jobs/{id}/requeue`).

**De-duplication and superseding.**
- **De-duplication:** `dedupe_key = review:{repo}#{pr}@{sha}`, enforced by a unique index. GitHub redelivers webhooks, and users click "redeliver"; the second insert is a no-op.
- **Superseding:** `supersede_key = {repo}#{pr}`. A push cancels queued jobs for older commits. A job that is already running re-checks before posting and skips if superseded.
- **Closing a PR** cancels its queued jobs.

**Fairness and cost.**
- **Fairness:** a claim skips installations that already have `per_installation_concurrency` jobs running, so one busy organisation can't occupy every worker. It's a soft limit: the count isn't atomic across workers, so it can be exceeded by up to (workers − 1) for a moment. Advisory locks would make it exact, which wasn't needed.
- **Cost:** `daily_reviews_per_installation` caps LLM spend per customer per day.

**Thin API, fat workers.**
- The webhook handler verifies the HMAC signature (constant-time compare) before parsing anything, filters events, and does one INSERT.
- So a burst of webhooks becomes queue depth, not timeouts: at 50 webhooks/s the API answered in 5–20 ms at p95 with 1–4 workers busy. At 8 workers on the same 8-core laptop it rose to 181 ms because of CPU contention, still far under GitHub's 10 s timeout.

**GitHub App authentication.**
- A JWT signed with the app's private key (RS256, valid 10 minutes) is exchanged for an installation token, which lasts 1 hour and is limited to that installation's repositories and the app's permissions.
- Tokens are cached and refreshed 5 minutes before they expire.

**Sandbox on a shared host.**
- Workers start ReviewPilot's sandbox containers through the host's Docker socket.
- **Gotcha:** `docker run -v` paths are *host* paths, so the worker's temp folder is mounted at the same path inside and outside the container (`TMPDIR=/tmp/rp-sandbox`).
- **Trade-off:** access to the Docker socket is root-equivalent on that host, so workers must run on machines dedicated to them.
- **At scale:** run each review's sandbox in a per-job microVM (Firecracker, gVisor), or as a Cloud Run job / Kubernetes Job in its own isolated environment.

## 4. Measured results (local, Docker Desktop on an 8-core / 8 GB Mac)

Simulated LLM time: 2 s per review. GitHub: a local fake with 50 ms latency per call. 400 webhooks sent at 50/s. Each worker container has 4 threads.

| Worker containers | Throughput (reviews/min) | Webhook-to-review p95 | Queue wait p95 | API p95 | Duplicates |
|---|---|---|---|---|---|
| 1 | 94 | 237 s | 235 s | 12 ms | 0 |
| 2 | 185 | 117 s | 114 s | 16 ms | 0 |
| 4 | 363 | 56 s | 54 s | 20 ms | 0 |
| 8 | 653 | 27 s | 24 s | 181 ms | 0 |

**How to read it:**
- **Throughput scales almost linearly with workers:** 1 → 8 gives 6.9×, or 87% efficiency. That's the point of a stateless worker pool on a shared queue.
- **Latency here is queueing:** with a burst of 400 jobs, p95 latency is mostly time spent waiting.
- **Little's law sizes the pool:** concurrent reviews = arrival rate × review time. For 1 review a second at 30 s each, you need about 30 concurrent slots.
- **The 8-worker run hit the laptop's limits:** 32 busy threads plus the API, Postgres and Prometheus on 8 cores raised API latency to 181 ms.
- **Connections are the next limit:** each worker process keeps up to 10 database connections and Postgres allows 100 by default. At about 9 worker containers, add PgBouncer or lower `RPCLOUD_DB_POOL_SIZE`.

**Failure experiments** (`loadtest/run.py`, raw results in `loadtest/results/`):

| Experiment | Result |
|---|---|
| Kill 1 of 4 workers with SIGKILL mid-run (lease 20 s) | 200/200 reviewed; its 4 in-flight jobs were reaped and retried; **0 duplicate reviews**; finished 38 s after the kill |
| 10% of GitHub API calls fail with 502 | **Before the fix:** 190/200 reviewed, 10 dead. A review makes about 10 GitHub calls, so with 10% per call, about 65% of attempts fail. **After adding request-level retries for idempotent calls:** 200/200 reviewed, 0 dead, 25 jobs needed a job-level retry, 0 duplicates |
| Every webhook delivered twice | 400 deliveries → 200 jobs → 200 reviews, **0 duplicates** (the second insert hits the unique de-duplication key) |
| Sandbox through the host's Docker, from inside a worker container | The worker ran the PR's tests in a `reviewpilot-sandbox` container; the test passed |

## 5. Kubernetes and Terraform

**Kubernetes** (`deploy/k8s/`, tried on a local kind cluster and in CI):
- **What runs where:** the API is a stateless Deployment (2+ replicas, PodDisruptionBudget, `maxUnavailable: 0`). Workers are a Deployment. Postgres is a StatefulSet with a volume; in production it would be Cloud SQL.
- **Autoscaling on the queue, not CPU.** Workers mostly wait on the LLM and GitHub, so CPU says little about the backlog. KEDA runs `SELECT count(*) FROM jobs WHERE status = 'running' OR (status = 'queued' AND run_after <= now())` and sets replicas to ceil(count / 4), 4 being the threads per pod. Scale-up adds up to 4 pods per 15 s; scale-down removes 1 pod a minute after 2 quiet minutes, so a short lull does not shed workers that are about to be needed.
- **Probes:** readiness checks the database (`/readyz`), so a pod gets no traffic until it can enqueue. Liveness is process-only (`/healthz`), so a database outage does not make Kubernetes restart every API pod, which would only add load.
- **Shutdown:** scale-downs and deploys send SIGTERM. The worker stops claiming, finishes its running jobs and exits; `terminationGracePeriodSeconds` covers a full lease. A pod that dies without warning is covered by leases, as on Compose.
- **Hardening:** non-root, read-only root filesystem, all capabilities dropped, seccomp RuntimeDefault, secrets from Kubernetes Secrets.
- **The sandbox is the open problem.** On Compose, workers start sandbox containers through the host's Docker socket. On Kubernetes that would mean mounting the node's container runtime into a pod, which is root on the node. The right design is a sandbox per job: a Kubernetes Job in a gVisor or Kata RuntimeClass, with no network. The local overlay uses the fake reviewer.

| Experiment (kind, 1 node, 4 GB Docker VM) | Result |
|---|---|
| 400 webhooks at 50/s, starting from 1 worker | First scale-up decision after 12 s, 8 workers ready at 50 s, 400/400 reviewed, 0 duplicates |
| Force-delete a worker pod mid-run | 200/200, its 4 in-flight jobs retried after lease expiry, 0 duplicates |
| `kubectl rollout restart` of the workers mid-run | 200/200, 0 retries (graceful hand-over), 0 duplicates |

Throughput there (143 reviews a minute at 8 workers) is not comparable with section 4: the cluster's own API server, kubelet and container runtime used about 2.5 of the laptop's 8 cores.

**Terraform** (`deploy/terraform/`): the VM, its startup script, service account and firewall rule. The running deployment was imported (`terraform import`) and `terraform plan` reports no changes, so the code is an exact description of production. State is local and gitignored; a team would keep it in a GCS bucket with locking.

## 6. Scaling path

| Load | Change |
|---|---|
| Today | One VM: API, workers, Postgres, Prometheus, Grafana in Docker Compose |
| 10× | Managed Postgres (Cloud SQL) with PgBouncer. The Kubernetes manifests on GKE: API replicas behind a load balancer, workers autoscaled by KEDA on queue depth (section 5) |
| 100× | Sandbox per job in microVMs. Pub/Sub for fan-out, with Postgres as the system of record. Per-tenant token budgets enforced before the LLM call. Cache reviews of identical diffs |
| Cost | The LLM dominates cost. Claude prompt caching cuts the repeated system prompt and tool definitions. Use a cheaper model for small diffs and a stronger one when the risk score is high |

## 7. What I would add next

- Per-tenant API keys and a usage page.
- OpenTelemetry traces across API → queue → worker → GitHub/LLM.
- A canary deploy with automatic rollback if the error rate rises.
- Encrypting stored review results.
