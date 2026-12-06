#!/usr/bin/env bash
# Build the image for the VM's CPU (amd64), copy it and the compose files over,
# and (re)start the stack. Zero-registry deploy: the image travels over SSH.
#   PROJECT=my-project ./deploy/gcp/deploy.sh
set -euo pipefail
PROJECT="${PROJECT:?set PROJECT}"
ZONE="${ZONE:-us-central1-a}"
NAME="${NAME:-rpcloud}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
[ -f deploy/gcp/prod.env ] || { echo "missing deploy/gcp/prod.env (copy prod.env.example)"; exit 1; }

IP=$(gcloud compute instances describe "$NAME" --project "$PROJECT" --zone "$ZONE" \
  --format 'value(networkInterfaces[0].accessConfigs[0].natIP)')
HOST="${IP//./-}.sslip.io"

# A separate tag, so the local (arm64) dev image is not replaced by the amd64 one.
docker buildx build --platform linux/amd64 -t reviewpilot-cloud:amd64 --load .
docker save reviewpilot-cloud:amd64 | gzip > /tmp/rpcloud-image.tar.gz
tar czf /tmp/rpcloud-bundle.tgz compose.yaml deploy/compose.prod.yaml deploy/Caddyfile \
  deploy/prometheus.yml deploy/alerts.yml deploy/grafana
SSH=(gcloud compute ssh "$NAME" --project "$PROJECT" --zone "$ZONE" --command)
[ -f deploy/gcp/github-app.pem ] || { echo "missing deploy/gcp/github-app.pem (the GitHub App's private key)"; exit 1; }
gcloud compute scp /tmp/rpcloud-image.tar.gz /tmp/rpcloud-bundle.tgz deploy/gcp/prod.env \
  deploy/gcp/github-app.pem "$NAME":/tmp/ --project "$PROJECT" --zone "$ZONE"
"${SSH[@]}" "set -e
  sudo mkdir -p /opt/rpcloud && cd /opt/rpcloud
  sudo tar xzf /tmp/rpcloud-bundle.tgz
  sudo cp /tmp/prod.env .env && echo SITE_HOST=$HOST | sudo tee -a .env >/dev/null
  sudo install -m 0444 /tmp/github-app.pem github-app.pem && rm -f /tmp/github-app.pem /tmp/prod.env
  gunzip -c /tmp/rpcloud-image.tar.gz | sudo docker load
  sudo docker tag reviewpilot-cloud:amd64 reviewpilot-cloud:dev
  # ReviewPilot's sandbox image (tests run in it), built once on the VM
  sudo docker image inspect reviewpilot-sandbox:2 >/dev/null 2>&1 || sudo docker compose -f compose.yaml \
    run --rm --no-deps worker python -c 'from reviewpilot.sandbox import build_image; build_image()' 
  sudo docker compose -f compose.yaml -f deploy/compose.prod.yaml up -d --remove-orphans
  sudo docker compose -f compose.yaml -f deploy/compose.prod.yaml ps"
echo "Deployed. Webhook URL: https://$HOST/webhooks/github"
