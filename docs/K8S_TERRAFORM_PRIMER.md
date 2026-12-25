# Kubernetes and Terraform: a plain-language primer for this project

About 2 hours. Read it once, look at the files it points to, then take the self-test at the end.
The goal is to explain, in an interview, **what these tools do, why this project uses them, and
what the experiments showed**. It is not to become an operator.

---

## Part 1: Kubernetes in 10 ideas

**1. The problem.** With Docker Compose, one machine runs all the containers. If the machine
dies, everything stops. If you need more workers, you change a number and restart by hand.
Kubernetes runs containers across a **cluster** of machines, keeps them running, and adds or removes
copies when told to.

**2. Pod.** The smallest thing Kubernetes runs: one container (sometimes a few) with its own
address. In this project, each API copy is a pod and each worker copy is a pod.

**3. Deployment.** "Keep N copies of this pod running." If a pod crashes or its machine dies,
Kubernetes starts a new one. Files: `deploy/k8s/base/api.yaml`, `worker.yaml`.

**4. Service.** A fixed name and address in front of changing pods. Workers find the database at
`postgres`, and traffic reaches whichever API pods are healthy. Pods come and go; the Service name stays.

**5. StatefulSet.** Like a Deployment, but for things that keep data, such as a database. Each pod
gets a stable name and its own disk that survives restarts. File: `deploy/k8s/base/postgres.yaml`.
(In real production you'd use a managed database such as Cloud SQL instead.)

**6. Probes.** Health checks Kubernetes runs on each pod:
- **Readiness** ("can you take traffic?"). The API's `/readyz` checks the database. A pod that fails
  it gets no traffic, but is not restarted.
- **Liveness** ("are you stuck?"). The API's `/healthz` only checks the process. A pod that fails it
  is restarted.
- **Why they differ:** if liveness checked the database, a database outage would make Kubernetes
  restart every API pod, which adds load and fixes nothing.

**7. Rolling update.** A deploy replaces pods a few at a time, so the service never goes down.
`maxUnavailable: 0` means "start the new pod before stopping an old one".

**8. Graceful shutdown.** Before stopping a pod, Kubernetes sends it a polite **SIGTERM** signal
and waits (`terminationGracePeriodSeconds`). Our workers then stop taking new jobs and finish the
ones they have. **Measured:** a rolling restart of every worker mid-run needed **0 retries** and
caused **0 duplicates**.

**9. Autoscaling with KEDA.** Kubernetes can add pods when CPU is high, but our workers mostly
*wait* for the AI model and GitHub, so CPU stays low even with a big backlog. **KEDA** scales on the
real demand instead: it asks Postgres how many jobs are waiting or running, and sets
`workers = jobs ÷ 4` (4 threads per pod), between 1 and 8. File: `deploy/k8s/base/keda.yaml`.
**Measured:** 400 webhooks at once → KEDA asked for more workers after 12 s and had 8 ready at 50 s;
every review was posted exactly once.

**10. Kustomize and kind.**
- **Kustomize** (`kubectl apply -k`) assembles a "base" set of files plus environment-specific
  changes (an "overlay"). Our `overlays/local` adds a fake GitHub and fake AI, so tests need no keys.
- **kind** ("Kubernetes in Docker") runs a small cluster on a laptop or in CI. **CI creates one on
  every push** and runs the smoke test.

**What to say honestly:** "I ran it on a local kind cluster and in CI, not on a managed cluster
like GKE or EKS, and I haven't operated Kubernetes in production."

---

## Part 2: Terraform in 6 ideas

**1. The problem.** Creating servers by clicking in a console, or by running a shell script once,
leaves no reliable record of what exists, and no safe way to repeat or undo it.

**2. Infrastructure as code.** You **describe** what should exist (a VM of this size, this disk,
this firewall rule) in `.tf` files. Terraform makes reality match. Files: `deploy/terraform/main.tf`.

**3. plan and apply.**
- `terraform plan` shows what *would* change, without changing anything.
- `terraform apply` makes those changes.
- `terraform destroy` removes everything it manages.

**4. State.** Terraform keeps a record (`terraform.tfstate`) of what it created, so the next plan
knows what already exists. Ours is a local file, kept out of git because it can hold sensitive
values. A team would keep it in a shared bucket with locking.

**5. Import.** Our VM had been created earlier with a script. I **imported** it into Terraform's
state, ran `terraform plan`, and it reported **"No changes"**. That proved the code exactly matched
the real server.

**6. What it bought us.** After the live demo (a real pull request reviewed on 25 Dec 2026),
`terraform destroy` removed the VM and firewall in about 2 minutes, stopping the bill. `terraform
apply` brings it back. The server is reproducible, not a one-off.

---

## Part 3: likely interview questions (short answers)

- **Why Kubernetes for this project?** To scale workers with the backlog and survive pod failures and
  deploys without losing or duplicating reviews. The experiments showed both.
- **Why scale on queue depth, not CPU?** Workers mostly wait on I/O; queue depth is the real demand.
- **Readiness vs liveness?** Readiness controls traffic; liveness triggers restarts. A database outage
  should fail readiness, not liveness.
- **What happens to running jobs during a deploy?** SIGTERM → stop claiming, finish current jobs, exit.
  A pod killed without warning is covered by leases: its jobs are retried by others.
- **What is missing on Kubernetes?** The test sandbox. On Compose it uses the host's Docker; on
  Kubernetes that would be root on the node. The fix is a sandbox per job (a Kubernetes Job in a
  gVisor or Kata runtime with no network).
- **Why Terraform?** Reviewable, repeatable infrastructure; the import plus a "no changes" plan proved
  it matches production; one command to create or destroy.

---

## Self-test (answers at the end)

**Multiple choice**
1. What does a Deployment do?
   A) Builds Docker images B) Keeps a set number of pod copies running C) Stores database data D) Opens firewall ports
2. Why does the API's liveness probe not check the database?
   A) It would be slow B) A database outage would restart every pod for no benefit C) Kubernetes forbids it D) The database has no health check
3. KEDA scales our workers on:
   A) CPU B) Memory C) The number of waiting and running jobs in Postgres D) Website visitors
4. With 4 threads per worker pod and 20 jobs waiting or running, KEDA asks for:
   A) 4 pods B) 5 pods C) 20 pods D) 80 pods
5. During a rolling restart, a worker that receives SIGTERM:
   A) Drops its jobs B) Finishes its current jobs, then exits C) Restarts the database D) Ignores it
6. A StatefulSet is used for:
   A) Stateless APIs B) Things that keep data, like a database C) Cron jobs D) Images
7. `terraform plan`:
   A) Creates the VM B) Shows what would change, without changing anything C) Deletes everything D) Logs in to GCP
8. After importing the live VM, `terraform plan` showed "No changes". This means:
   A) Terraform is broken B) The code matches what is running C) The VM was deleted D) Nothing was imported
9. What did `terraform destroy` do on 25 Dec 2026?
   A) Deleted the GitHub repo B) Removed the VM and firewall rule to stop billing C) Deleted the trade bot D) Nothing
10. kind is:
    A) A cloud provider B) Kubernetes running inside Docker, for laptops and CI C) A database D) A monitoring tool

**True or false**
11. A pod that fails its readiness probe is restarted.
12. KEDA had 8 workers ready about 50 seconds into a 400-webhook burst.
13. A rolling restart of all workers mid-run caused duplicate reviews.
14. Terraform state is committed to the public repository.
15. Our Kubernetes setup has run on GKE in production.
16. A Service gives pods a stable name even as pods are replaced.

<details><summary>Answers</summary>

1 B · 2 B · 3 C · 4 B · 5 B · 6 B · 7 B · 8 B · 9 B · 10 B ·
11 False (it gets no traffic; liveness failures restart) · 12 True · 13 False (0 duplicates, 0 retries) ·
14 False (kept out of git) · 15 False (kind locally and in CI only) · 16 True
</details>
