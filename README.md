# ReviewPilot Cloud

[ReviewPilot](https://github.com/yashm02/reviewpilot) is an AI code-review agent. ReviewPilot Cloud runs it **as a service**: a GitHub App that reviews every pull request in every repository that installs it. It never drops a review, never posts the same one twice, and never reviews stale code, while scaling out with more workers.

```
GitHub ──signed webhook──► API ──INSERT──► Postgres job queue ◄──SKIP LOCKED── workers ×N ──► LLM + sandbox
                                                                                   └──► review posted on the PR
Prometheus + Grafana: traffic, queue depth, latency, errors, LLM tokens
```

![Grafana dashboard during a load test: 500 webhooks, 4 workers, 3% of GitHub calls failing](docs/img/grafana.png)

## Live demo

On 25 Dec 2026 the deployed service reviewed [this pull request](https://github.com/yashm02/reviewpilot-demo/pull/1):
GitHub sent the webhook, a worker ran the review (Gemini, 4 turns, 3 tool calls, 102 s) and posted it.
It caught both planted bugs: broken pagination and floating-point money maths, which breaks the repository's own rules.

<img src="docs/img/live-review.png" alt="The review ReviewPilot Cloud posted on the demo pull request" width="560">

The GCP VM was then shut down to stop its cost. It can be recreated with `terraform apply` (below).

## Results (local load and chaos tests)

Simulated 2-second reviews, 400 webhooks at 50/s, 4 threads per worker container:

| Workers | Reviews/min | Webhook → review p95 | API p95 | Duplicate reviews |
|---|---|---|---|---|
| 1 | 94 | 237 s | 12 ms | 0 |
| 2 | 185 | 117 s | 16 ms | 0 |
| 4 | 363 | 56 s | 20 ms | 0 |
| 8 | 653 | 27 s | 181 ms (laptop CPU saturated) | 0 |

| Failure test | Result |
|---|---|
| A worker killed with SIGKILL mid-review | All 200 reviewed: in-flight jobs came back when their leases expired. 0 duplicates |
| 10% of GitHub API calls fail | 200/200 reviewed after adding request-level retries (before the fix: 10 lost). 0 duplicates |
| Every webhook delivered twice | 400 deliveries → 200 reviews, 0 duplicates |

**On Kubernetes** (local kind cluster, KEDA scaling workers on queue depth, 1 to 8 pods):

| Test | Result |
|---|---|
| Burst of 400 webhooks on 1 worker | KEDA asked for more workers 12 s in and had 8 ready at 50 s. 400/400 reviewed, 0 duplicates |
| A worker pod force-deleted mid-run (no SIGTERM) | 200/200 reviewed: its 4 in-flight jobs were retried after their leases expired. 0 duplicates |
| Rolling restart of every worker mid-run (a deploy) | 200/200 reviewed, **0 retries**: each pod finished its jobs on SIGTERM before exiting. 0 duplicates |

These test behaviour, not speed: the single-node cluster runs inside a 4 GB Docker VM on a laptop, where Kubernetes' own components used about 2.5 of the 8 cores.

The design, trade-offs and scaling path are in [`docs/DESIGN.md`](docs/DESIGN.md). Interview prep and a self-test are in [`docs/HOW_IT_WORKS.md`](docs/HOW_IT_WORKS.md).

## How it works

- **API** (FastAPI): verifies GitHub's HMAC signature, filters events (opened, synchronize, reopened, ready_for_review; drafts skipped; closing a PR cancels its queued jobs) and enqueues. About 5 ms, so GitHub's 10-second timeout is never at risk.
- **Queue** (Postgres, `FOR UPDATE SKIP LOCKED`):
  - leases, heartbeats and a reaper;
  - exponential backoff with jitter, then a dead-letter state;
  - de-duplication per commit, and superseding of older commits;
  - per-installation fairness and a daily cost cap.
- **Workers**:
  - authenticate as the GitHub App (JWT exchanged for a cached installation token);
  - download the PR, run ReviewPilot (Claude or Gemini, tests in its Docker sandbox), and post a COMMENT review;
  - before posting, check that the job still belongs to them, that the commit is still current, and that the review isn't already there (a hidden marker);
  - shut down gracefully on SIGTERM.
- **Observability**:
  - Prometheus metrics (traffic, queue depth, oldest waiting job, queue wait, job duration, end-to-end latency, outcomes, LLM tokens, reaped leases);
  - a provisioned Grafana dashboard, alert rules, and JSON logs with job ids.

## Run it locally

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
docker build -t reviewpilot-cloud:dev .

# The whole stack with a fake GitHub and a fake LLM (no keys, no cost)
docker compose -f compose.yaml -f compose.loadtest.yaml up -d --scale worker=2
RPCLOUD_GITHUB_WEBHOOK_SECRET=loadtest-secret uv run rpcloud send-webhook --number 1
open http://localhost:3000          # Grafana dashboard "ReviewPilot Cloud"

# Experiments
uv run python loadtest/run.py scaling   # 1, 2, 4, 8 workers
uv run python loadtest/run.py chaos     # kill a worker mid-run
uv run python loadtest/run.py flaky     # 10% of GitHub calls fail
uv run python loadtest/run.py redelivery
uv run locust -f loadtest/locustfile.py --headless -u 100 -r 20 -t 60s --host http://localhost:8000
```

Tests (real Postgres, fake GitHub, fake LLM):

```bash
docker run -d --name rpcloud-testdb -e POSTGRES_USER=rpcloud -e POSTGRES_PASSWORD=rpcloud \
  -e POSTGRES_DB=rpcloud -p 55432:5432 postgres:17-alpine
uv run pytest -q
```

## Deploy (Google Cloud, one VM)

> Status: the demo deployment ran from 6 to 25 Dec 2026 and was then destroyed with
> `terraform destroy` to stop billing. The steps below (or `deploy/terraform`) recreate it.

1. **Create a GitHub App:**
   - Webhook URL: `https://<vm-ip-with-dashes>.sslip.io/webhooks/github`, plus a webhook secret.
   - Permissions: Contents read, Pull requests read and write, Metadata read.
   - Events: Pull request.
   - Download its private key to `deploy/gcp/github-app.pem`.
2. **Fill in settings:** copy `deploy/gcp/prod.env.example` to `deploy/gcp/prod.env`.
3. **Create the VM and deploy:**
   ```bash
   PROJECT=<gcp-project> ./deploy/gcp/create-vm.sh   # e2-micro, Compute Engine's free tier
   PROJECT=<gcp-project> ./deploy/gcp/deploy.sh      # builds amd64, ships over SSH, starts the stack
   ```
   Caddy gets an HTTPS certificate automatically.
4. **Install the app** on a repository and open a pull request.

**CI** (GitHub Actions) runs on every push:
- lint;
- the tests against a Postgres service container;
- an end-to-end smoke test of the real containers (30 webhooks → 30 reviews, no duplicates);
- the same smoke test on a Kubernetes cluster created in CI (kind + KEDA + the manifests);
- `terraform fmt` and `terraform validate`.

Pushes to `main` publish the image to GHCR.

## Run on Kubernetes

`deploy/k8s/` holds Kustomize manifests:
- **Postgres** as a StatefulSet with a persistent volume (a managed database in production);
- the **API** as a 2-replica Deployment with readiness (`/readyz`, checks the database) and liveness (`/healthz`) probes, a PodDisruptionBudget and zero-downtime rolling updates;
- **workers** as a Deployment that **KEDA** scales on queue depth: replicas = ceil(running + ready jobs / 4), from 1 to 8. A 15-minute termination grace period lets a removed pod finish its jobs;
- non-root, read-only containers with all capabilities dropped, and a wait-for-database init container.

```bash
kind create cluster --name rpcloud --config deploy/k8s/kind.yaml
docker build -t reviewpilot-cloud:dev . && kind load docker-image reviewpilot-cloud:dev --name rpcloud
helm repo add kedacore https://kedacore.github.io/charts
helm install keda kedacore/keda --namespace keda --create-namespace --wait
kubectl apply -k deploy/k8s/overlays/local          # fake GitHub + fake LLM, no keys
uv run python loadtest/k8s.py all                    # smoke, autoscale, kill, rollout
```

The local overlay runs the fake reviewer. Real reviews run tests in ReviewPilot's Docker sandbox, which needs a Docker daemon; on Kubernetes that would be a per-job sandbox (gVisor or Kata Containers), not the node's Docker socket.

## Infrastructure as code (Terraform)

`deploy/terraform/` describes the Google Cloud VM and its firewall. The live deployment was imported into it, and `terraform plan` reports **no changes**: the code matches what is running.

```bash
cd deploy/terraform
cp terraform.tfvars.example terraform.tfvars        # set project
terraform init && terraform plan
terraform apply                                     # create (or update) the VM and firewall
terraform destroy                                   # remove everything
```

## Configuration

Environment variables, prefix `RPCLOUD_` (see `src/rpcloud/config.py`):

| Setting | Variables |
|---|---|
| Database | `DATABASE_URL` |
| GitHub App | `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY` (PEM text or a file path), `GITHUB_WEBHOOK_SECRET` |
| Reviewer | `REVIEWER` (`reviewpilot` or `fake`) |
| Queue | `LEASE_SECONDS`, `MAX_ATTEMPTS`, `RETRY_BASE_SECONDS` |
| Limits | `PER_INSTALLATION_CONCURRENCY`, `DAILY_REVIEWS_PER_INSTALLATION` |
| Workers | `WORKER_THREADS` |
| Admin endpoints | `ADMIN_TOKEN` |

The reviewer itself reads ReviewPilot's settings (`REVIEWPILOT_PROVIDER`, `ANTHROPIC_API_KEY` / `GEMINI_API_KEY`, `REVIEWPILOT_SANDBOX`).

## Layout

```
src/rpcloud/   api, queue, worker, jobs, github_app, http_retry, metrics, logs, db, config,
               fake_github (for tests), fake_llm (for load tests), cli
tests/         queue guarantees, webhooks, auth, end-to-end flows with failures
loadtest/      run.py (scaling, chaos, flaky, redelivery, smoke), k8s.py (smoke, autoscale,
               kill, rollout), locustfile.py, results/
deploy/        prometheus, alerts, grafana dashboard, Caddy, prod compose, gcp/ scripts,
               k8s/ (Kustomize + KEDA), terraform/ (the GCP VM and firewall)
vendor/        the ReviewPilot wheel (so builds need no access to its repository)
```
