# One VM running the Docker Compose stack (deploy/compose.prod.yaml): Caddy for HTTPS,
# the API, workers, Postgres, Prometheus and Grafana. deploy/gcp/deploy.sh ships the
# image and configuration to it. The same infrastructure as deploy/gcp/create-vm.sh,
# as code: reviewable, repeatable, and destroyable with one command.

data "google_compute_default_service_account" "default" {}

resource "google_compute_instance" "rpcloud" {
  name         = var.name
  machine_type = var.machine_type
  zone         = var.zone
  tags         = ["rpcloud-web"]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = var.disk_gb
      type  = "pd-standard"
    }
  }

  network_interface {
    network = "default"
    access_config {} # an ephemeral public IP; webhooks reach it at <ip>.sslip.io
  }

  # The project's default compute account with the default scopes (what gcloud attaches).
  # The service calls no Google APIs, so a dedicated account with only logging and
  # monitoring would be tighter; changing it requires stopping the VM.
  service_account {
    email = data.google_compute_default_service_account.default.email
    scopes = [
      "https://www.googleapis.com/auth/devstorage.read_only",
      "https://www.googleapis.com/auth/logging.write",
      "https://www.googleapis.com/auth/monitoring.write",
      "https://www.googleapis.com/auth/pubsub",
      "https://www.googleapis.com/auth/service.management.readonly",
      "https://www.googleapis.com/auth/servicecontrol",
      "https://www.googleapis.com/auth/trace.append",
    ]
  }

  # Installs Docker and Compose and adds swap, on every boot (idempotent).
  metadata = {
    startup-script = file("${path.module}/../gcp/startup.sh")
  }

  lifecycle {
    # "debian-12" resolves to a dated image; a newer one must not replace a running VM.
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }
}

resource "google_compute_firewall" "web" {
  name          = "rpcloud-web"
  network       = "default"
  description   = "HTTPS for GitHub webhooks"
  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["rpcloud-web"]

  allow {
    protocol = "tcp"
    ports    = ["80"] # Caddy: HTTP-01 certificate challenge, then redirect to HTTPS
  }

  allow {
    protocol = "tcp"
    ports    = ["443"]
  }
}
