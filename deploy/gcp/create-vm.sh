#!/usr/bin/env bash
# Create the VM and firewall rules (once). Defaults to an e2-micro in us-central1,
# which is inside Compute Engine's always-free tier (1 per billing account).
#   PROJECT=my-project ./deploy/gcp/create-vm.sh
set -euo pipefail
PROJECT="${PROJECT:?set PROJECT}"
ZONE="${ZONE:-us-central1-a}"
NAME="${NAME:-rpcloud}"
MACHINE="${MACHINE:-e2-micro}"
HERE="$(cd "$(dirname "$0")" && pwd)"

gcloud compute instances create "$NAME" --project "$PROJECT" --zone "$ZONE" \
  --machine-type "$MACHINE" --image-family debian-12 --image-project debian-cloud \
  --boot-disk-size 30GB --boot-disk-type pd-standard \
  --tags rpcloud-web --metadata-from-file startup-script="$HERE/startup.sh"

gcloud compute firewall-rules describe rpcloud-web --project "$PROJECT" >/dev/null 2>&1 || \
  gcloud compute firewall-rules create rpcloud-web --project "$PROJECT" \
    --allow tcp:80,tcp:443 --target-tags rpcloud-web --description "HTTPS for GitHub webhooks"

IP=$(gcloud compute instances describe "$NAME" --project "$PROJECT" --zone "$ZONE" \
  --format 'value(networkInterfaces[0].accessConfigs[0].natIP)')
echo "VM ready at $IP. Webhook URL: https://${IP//./-}.sslip.io/webhooks/github"
