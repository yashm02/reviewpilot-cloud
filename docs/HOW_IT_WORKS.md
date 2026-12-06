# How ReviewPilot Cloud works: study guide and interview prep

Read [`DESIGN.md`](DESIGN.md) first: it has the architecture, the decisions and the numbers. This guide explains each idea simply, lists the questions an interviewer is likely to ask, and ends with a self-test of 35 multiple-choice and 15 true/false questions.

---

## 1. The 60-second pitch

> "I turned my AI code reviewer into a service: a GitHub App that reviews every pull request automatically. The API only verifies GitHub's signature and enqueues a job in Postgres, in about 5 ms. Workers claim jobs with `SELECT … FOR UPDATE SKIP LOCKED`, run the review in a sandbox, and post it. Jobs have leases, so a crashed worker's job is retried; retries back off with jitter and end in a dead-letter state. A per-commit de-duplication key plus a marker checked before posting means there are never duplicate reviews, even when I killed workers mid-review in a chaos test. Throughput scaled from 94 to 653 reviews a minute going from 1 to 8 workers, and Prometheus and Grafana show queue depth, latency and errors. The interesting bug the load tests found: with 10% of GitHub calls failing, job-level retries alone lost 5% of reviews, because failure compounds over ten calls per review; adding request-level retries for safe calls fixed it."

**Numbers to remember:**
- **Scaling:** 94 / 185 / 363 / 653 reviews a minute with 1 / 2 / 4 / 8 workers (87% of linear).
- **API p95:** 12–20 ms, rising to 181 ms when the laptop's CPU was saturated.
- **Chaos and duplicates:** 0 duplicate reviews across every chaos test; 400 deliveries → 200 reviews.
- **Flaky GitHub:** 10 of 200 lost before the fix, 0 after.
- **Timeouts:** lease 15 minutes in production (20 s in the chaos test); GitHub's webhook timeout is 10 s.

## 2. Concepts in plain words

| Concept | Plain explanation | Where |
|---|---|---|
| Webhook | GitHub calls your URL when something happens (a PR is opened) | `api.py` |
| HMAC signature | GitHub hashes the body with a shared secret; you recompute and compare, so nobody else can fake events. Compare in constant time so timing doesn't leak the answer | `github_app.verify_signature` |
| GitHub App | An identity that installs on repositories with limited permissions; authenticates as JWT → installation token | `github_app.py` |
| Job queue | A to-do list workers take from, so slow work happens outside the web request | `queue.py` |
| `SKIP LOCKED` | "Give me a row nobody else has locked." Many workers can claim jobs at once without waiting or getting the same job | `queue.claim` |
| Lease / heartbeat | A claim with an expiry; the worker renews it while alive. If it dies, the job becomes available again | `claim`, `heartbeat`, `reap` |
| At-least-once | Every job runs one or more times, never zero; so the work must be safe to repeat | `jobs.py` (marker) |
| Idempotent | Doing it twice has the same effect as once (GET is; "post a review" is not unless you check first) | `already_posted`, `RetryTransport` |
| Exponential backoff + jitter | Wait longer after each failure, with randomness so retries don't all arrive at once | `queue.backoff_seconds` |
| Dead-letter | Where jobs go after too many failures, for a person to inspect | status `dead`, `/admin/jobs/{id}/requeue` |
| De-duplication | The same commit is enqueued once, whatever GitHub redelivers | unique index on `dedupe_key` |
| Superseding | A newer commit cancels queued work for older commits | `supersede_key` |
| Fairness | One customer cannot occupy every worker | `per_installation_concurrency` |
| Graceful shutdown | On SIGTERM, stop taking jobs and finish the current ones | `Worker.request_stop` |
| Golden signals | Traffic, errors, latency, saturation: what to monitor | `metrics.py`, dashboard |
| Little's law | Jobs in progress = arrival rate × time per job; it sizes the worker pool | DESIGN §4 |

## 3. Walk-through of one pull request

1. A developer pushes. GitHub sends `pull_request` / `synchronize` to `/webhooks/github`, signed with the secret.
2. The API checks the signature, ignores drafts and other actions, and enqueues `review:{repo}#{n}@{sha}`. In the same transaction it cancels queued jobs for older commits of that PR, then returns `202`.
3. A worker thread claims the job. Its lease starts and a heartbeat thread keeps renewing it.
4. The worker gets an installation token: a cached token, or a fresh JWT exchanged for one. It reads the PR. If the head commit has changed, it skips.
5. It downloads the code, runs ReviewPilot (LLM plus sandboxed tests), then checks again: does it still own the lease? Is there a newer job for this PR? Is the review already posted (marker)?
6. It posts one COMMENT review with inline comments and marks the job `done`. The metrics and logs carry the job id.
7. **If anything fails:**
   - a transient error goes back to the queue with a backoff delay;
   - a permanent error (PR deleted) goes to `dead`;
   - a dead worker means its lease expires and the job is retried by someone else.

## 4. Interview questions and answers

**Q: Why not do the review inside the webhook request?**
- A review takes 30 s to minutes, and GitHub times out deliveries after 10 s, then retries them.
- Bursts would turn into failed requests.
- Separating ingestion from processing turns bursts into queue depth, which you can monitor and scale.

**Q: Why Postgres as the queue?**
- One less system to run, and jobs are queryable rows.
- `SKIP LOCKED` gives safe concurrent claims, and the measured bottleneck was CPU, not the database.
- I'd move to Pub/Sub or SQS at much higher rates, or when other systems need the same events, keeping Postgres as the record of job state.

**Q: How do you guarantee no duplicate reviews?**
- You can't get exactly-once delivery over a network, so I made the effect idempotent, in three layers:
  1. a unique de-duplication key per commit, for redeliveries;
  2. lease ownership checked on every write, so a worker that lost its job can't finish it;
  3. a hidden marker in the review, checked before posting, for a crash after posting but before marking the job done.
- The chaos and redelivery tests show 0 duplicates.

**Q: A worker is killed mid-job. What happens?**
- Its heartbeats stop, the lease expires, and the reaper (any worker, every 15 s) returns the job to the queue with its attempt counted.
- If the dead worker somehow comes back, its writes fail, because they require `locked_by` to match.

**Q: How do you choose the lease length?**
- It has to be longer than the time between heartbeats (lease/3) plus pauses such as garbage collection and network blips, or live jobs get reaped.
- It also sets how quickly a crashed job is picked up again.
- I use 15 minutes in production, with a heartbeat every 5 minutes, and 20 s in the chaos test to make recovery quick.

**Q: Why jitter?**
- Without it, every job that failed when GitHub went down retries at the same moment GitHub comes back, and knocks it over again (the thundering herd).

**Q: What did the load tests teach you?**
1. Throughput scales almost linearly with workers, until the machine's CPU saturates.
2. With an unreliable dependency, failure compounds over the many calls a job makes. Retry the cheap, safe call, not just the whole job.
3. Database connections are the next limit: workers × pool size has to stay below Postgres's `max_connections`. Use PgBouncer.

**Q: How would you scale to 100× and many customers?**
- API on Cloud Run, managed Postgres with PgBouncer.
- Workers autoscaled on the age of the oldest waiting job.
- A per-job microVM sandbox.
- Per-tenant budgets, and caching reviews of identical diffs.
- Cheaper models for small diffs.

**Q: What do you monitor and alert on?**
- **Alert on symptoms users feel:** the oldest waiting job over 10 minutes, jobs dying, no workers, a spike in bad signatures.
- **Dashboards:** the four golden signals plus LLM tokens (cost).

**Q: Security?**
- Signature check before parsing anything, and constant-time comparison.
- Least-privilege app permissions; installation tokens that expire.
- Untrusted code runs only in the sandbox.
- The Docker socket is root-equivalent, so workers run on dedicated machines; per-job microVMs are the next step.
- Admin endpoints need a token. Secrets live in env files that are never committed.

**Q: How does it run on Kubernetes, and how does it scale?**
- API: a stateless Deployment with 2+ replicas behind a Service. Workers: a Deployment. Postgres: a StatefulSet (Cloud SQL in production).
- KEDA scales workers on the queue itself: it asks Postgres how many jobs are running or ready, and sets replicas to that number divided by 4 (threads per pod), between 1 and 8.
- Measured on a local cluster: the first scale-up decision 12 s into a 400-webhook burst, 8 workers ready at 50 s, every review posted once.

**Q: Why scale on queue depth instead of CPU?**
- Workers spend most of their time waiting for the LLM and GitHub, so CPU stays low even with a huge backlog.
- Queue depth is the actual demand, so it is the right signal.

**Q: What is the difference between the readiness and liveness probes?**
- Readiness (`/readyz`) checks the database: a pod that cannot enqueue gets no traffic.
- Liveness (`/healthz`) only checks the process. If it checked the database, an outage would make Kubernetes restart every pod, adding load for no gain.

**Q: What happens to running reviews during a deploy?**
- Kubernetes sends SIGTERM. The worker stops claiming new jobs, finishes the ones it has, and exits. The grace period (15 minutes) covers a full lease.
- Measured: a rolling restart mid-run needed 0 retries and caused 0 duplicates. A pod deleted without warning lost nothing either: its 4 jobs came back when their leases expired.

**Q: What did Terraform add?**
- The VM, firewall and startup script as reviewable code instead of a shell script.
- I imported the running deployment and `terraform plan` showed no changes, which proves the code matches production. `terraform destroy` removes it all.

**Q: What is still missing on Kubernetes?**
- The test sandbox. On Compose it uses the host's Docker socket, which on Kubernetes would mean root on the node. The fix is a sandbox per job: a Kubernetes Job in a gVisor or Kata runtime with no network.

## 5. Self-test (answers hidden; pick one)

**1. Why does the webhook handler only enqueue?**
A) Python is slow B) GitHub times out after 10 s and reviews take minutes; bursts become queue depth C) Postgres requires it D) To save tokens
<details><summary>Answer</summary>B</details>

**2. What does `FOR UPDATE SKIP LOCKED` do?**
A) Deletes locked rows B) Locks the whole table C) Returns rows not locked by others, so workers don't block or collide D) Skips the WHERE clause
<details><summary>Answer</summary>C</details>

**3. A worker is SIGKILLed mid-job. How is the job recovered?**
A) It is lost B) The lease expires and the reaper re-queues it C) GitHub resends it D) Postgres rolls it back automatically
<details><summary>Answer</summary>B</details>

**4. What delivery guarantee does the queue give?**
A) At-most-once B) Exactly-once C) At-least-once D) Best-effort
<details><summary>Answer</summary>C — so handlers must be idempotent.</details>

**5. What prevents a second review after a crash between posting and marking done?**
A) The unique index B) A hidden marker checked before posting C) The lease D) Jitter
<details><summary>Answer</summary>B</details>

**6. What does the dedupe key `review:{repo}#{pr}@{sha}` protect against?**
A) Stale code B) Webhook redeliveries creating duplicate jobs C) Slow workers D) Bad signatures
<details><summary>Answer</summary>B</details>

**7. What is superseding?**
A) Retrying a failed job B) A newer commit cancelling queued jobs for older commits of the same PR C) Deleting dead jobs D) Scaling workers
<details><summary>Answer</summary>B</details>

**8. Why add jitter to backoff?**
A) Security B) Avoid all retries hitting a recovering service at once C) Make tests faster D) Save memory
<details><summary>Answer</summary>B</details>

**9. A GitHub 404 for the PR is…**
A) Retried forever B) A permanent failure: straight to dead C) Ignored and marked done D) Retried with no backoff
<details><summary>Answer</summary>B</details>

**10. Why are review POSTs not retried at the HTTP level?**
A) GitHub forbids it B) If the response is lost after GitHub accepted the review, a blind retry posts twice C) POSTs never fail D) It would be too slow
<details><summary>Answer</summary>B</details>

**11. Before the fix, 10% failing GitHub calls lost 10 of 200 reviews because…**
A) The database crashed B) Failure compounds across ~10 calls per review, so most attempts failed and some ran out of retries C) The webhook secret was wrong D) Leases were too long
<details><summary>Answer</summary>B</details>

**12. How does the GitHub App authenticate to act on a repository?**
A) The user's password B) JWT signed with the app's private key, exchanged for a 1-hour installation token C) A personal access token D) OAuth device flow
<details><summary>Answer</summary>B</details>

**13. Why compare HMAC signatures with `compare_digest`?**
A) Faster B) Constant time, so response timing doesn't leak how many characters matched C) It handles Unicode D) GitHub requires the function name
<details><summary>Answer</summary>B</details>

**14. The worker gets SIGTERM during a deploy. It…**
A) Exits immediately B) Stops claiming new jobs and finishes running ones C) Deletes its jobs D) Restarts the database
<details><summary>Answer</summary>B</details>

**15. What does `per_installation_concurrency` provide?**
A) Security B) Fairness: one tenant can't use all workers C) Faster LLM calls D) Deduplication
<details><summary>Answer</summary>B</details>

**16. Why is that fairness limit called "soft"?**
A) It is optional B) The count isn't atomic across workers, so it can briefly be exceeded C) It only applies on weekends D) It's enforced by GitHub
<details><summary>Answer</summary>B</details>

**17. 1 → 8 workers raised throughput from 94 to 653/min. What does that show?**
A) The database is the bottleneck B) Near-linear horizontal scaling of stateless workers on a shared queue C) The LLM got faster D) Nothing
<details><summary>Answer</summary>B</details>

**18. At 8 workers, API p95 rose to 181 ms. Most likely cause?**
A) Postgres locks B) CPU saturation on the laptop (32 busy threads + services on 8 cores) C) GitHub latency D) A memory leak
<details><summary>Answer</summary>B</details>

**19. Little's law relates…**
A) Cost and tokens B) Jobs in progress = arrival rate × time per job C) Errors and latency D) Workers and memory
<details><summary>Answer</summary>B</details>

**20. Which metric best triggers "add workers"?**
A) CPU of the API B) Age of the oldest waiting job (or queue depth) C) Number of installations D) Token count
<details><summary>Answer</summary>B</details>

**21. Why mount the worker's temp folder at the same path on host and container?**
A) Speed B) `docker run -v` paths are resolved by the host daemon, so paths must exist on the host C) Security D) Required by Postgres
<details><summary>Answer</summary>B</details>

**22. Why is mounting the Docker socket a risk?**
A) It's slow B) Socket access is root-equivalent on the host C) It breaks networking D) It's not a risk
<details><summary>Answer</summary>B</details>

**23. Why a fake GitHub and fake LLM for load tests?**
A) Real ones are illegal to test B) Measure the service itself, reproducibly, with injectable latency and errors, at zero cost C) They're faster to write than tests D) GitHub has no API
<details><summary>Answer</summary>B</details>

**24. What does the reaper do?**
A) Deletes old jobs B) Returns jobs with expired leases to the queue (or dead if out of attempts) C) Kills workers D) Rotates tokens
<details><summary>Answer</summary>B</details>

**25. A worker that lost its lease tries to complete the job. Result?**
A) It succeeds B) The update matches no row because `locked_by` differs, so it fails safely C) The database crashes D) Two reviews are posted
<details><summary>Answer</summary>B</details>

**26. The four golden signals are…**
A) CPU, RAM, disk, network B) Traffic, errors, latency, saturation C) Logs, traces, metrics, alerts D) Uptime, cost, users, revenue
<details><summary>Answer</summary>B</details>

**27. Why alert on "oldest waiting job > 10 min" rather than "CPU > 80%"?**
A) CPU can't be measured B) Alert on symptoms users feel; high CPU may be harmless C) Prometheus can't read CPU D) It's cheaper
<details><summary>Answer</summary>B</details>

**28. What happens when a PR is closed?**
A) Nothing B) Its queued jobs are cancelled C) The review is deleted D) The app uninstalls
<details><summary>Answer</summary>B</details>

**29. Why vendor the ReviewPilot wheel in the repo?**
A) Speed B) CI and Docker builds need no access to the private ReviewPilot repository C) License D) Python requires it
<details><summary>Answer</summary>B</details>

**30. The next bottleneck after CPU when adding workers is likely…**
A) DNS B) Postgres connections (workers × pool size vs max_connections): add PgBouncer C) GitHub stars D) Disk space
<details><summary>Answer</summary>B</details>

**True or false**

**31.** Exactly-once delivery is achievable across a network with enough retries.
<details><summary>Answer</summary>False: make the effect idempotent instead.</details>

**32.** Every write a worker makes to a job checks that it still holds the lease.
<details><summary>Answer</summary>True</details>

**33.** GitHub webhooks are retried by GitHub, so de-duplication matters.
<details><summary>Answer</summary>True (and people can click "Redeliver").</details>

**34.** Draft pull requests are reviewed immediately.
<details><summary>Answer</summary>False: skipped until ready_for_review.</details>

**35.** The API parses the JSON body before checking the signature.
<details><summary>Answer</summary>False: signature first.</details>

**36.** Installation tokens last about an hour and are cached until 5 minutes before expiry.
<details><summary>Answer</summary>True</details>

**37.** In the chaos test, killing a worker caused duplicate reviews.
<details><summary>Answer</summary>False: 0 duplicates.</details>

**38.** A daily review cap per installation bounds LLM cost.
<details><summary>Answer</summary>True</details>

**39.** The load tests used real LLM calls.
<details><summary>Answer</summary>False: a fake LLM with simulated latency, to measure the service at zero cost.</details>

**40.** Postgres-as-queue would need replacing before reaching 650 reviews a minute.
<details><summary>Answer</summary>False: the measured limit was CPU; Postgres handles far more.</details>

### Kubernetes and Terraform

**41. What does KEDA scale the workers on?**
A) CPU usage B) Memory usage C) Queue depth: running plus ready jobs, from Postgres D) The number of API requests
<details><summary>Answer</summary>C</details>

**42. With 4 threads per worker pod and 20 jobs running or ready, how many worker pods does KEDA ask for?**
A) 4 B) 5 C) 20 D) 80
<details><summary>Answer</summary>B (20 / 4 = 5, within the 1–8 limit)</details>

**43. Why does the liveness probe not check the database?**
A) It would be too slow B) A database outage would restart every pod and add load for no gain C) Kubernetes forbids it D) The database has no health endpoint
<details><summary>Answer</summary>B</details>

**44. During `kubectl rollout restart` of the workers, how many jobs needed a retry?**
A) All of them B) About half C) The ones in flight D) None: each pod finished its jobs on SIGTERM
<details><summary>Answer</summary>D</details>

**45. A worker pod is force-deleted with no grace period. What recovers its jobs?**
A) Kubernetes restarts the job B) The lease expires and the jobs are retried C) KEDA D) GitHub redelivers the webhook
<details><summary>Answer</summary>B</details>

**46.** `terraform plan` showing "No changes" after importing the VM means the code matches what is running.
<details><summary>Answer</summary>True</details>

**47.** Scaling on CPU would work well for these workers.
<details><summary>Answer</summary>False: they mostly wait on the LLM and GitHub, so CPU stays low with a big backlog.</details>

**48.** The API's PodDisruptionBudget keeps at least one API pod running during node maintenance.
<details><summary>Answer</summary>True</details>

**49.** On Kubernetes, mounting the node's container runtime into worker pods is a safe way to run the test sandbox.
<details><summary>Answer</summary>False: it is root-equivalent on the node. Use a per-job sandbox (gVisor or Kata) instead.</details>

**50.** The throughput measured on the local kind cluster should be compared directly with the Docker Compose results.
<details><summary>Answer</summary>False: Kubernetes' own components used about 2.5 of the 8 cores on the laptop; those runs test behaviour, not speed.</details>
