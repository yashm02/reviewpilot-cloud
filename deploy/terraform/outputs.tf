output "ip" {
  value = google_compute_instance.rpcloud.network_interface[0].access_config[0].nat_ip
}

output "webhook_url" {
  description = "Set this as the GitHub App's webhook URL."
  value       = "https://${replace(google_compute_instance.rpcloud.network_interface[0].access_config[0].nat_ip, ".", "-")}.sslip.io/webhooks/github"
}
