variable "project" {
  description = "Google Cloud project ID."
  type        = string
}

variable "region" {
  description = "Region. us-central1, us-west1 and us-east1 have the always-free e2-micro."
  type        = string
  default     = "us-central1"
}

variable "zone" {
  type    = string
  default = "us-central1-a"
}

variable "name" {
  description = "VM name."
  type        = string
  default     = "rpcloud"
}

variable "machine_type" {
  description = "e2-micro is free (one per billing account); e2-small for more workers."
  type        = string
  default     = "e2-micro"
}

variable "disk_gb" {
  type    = number
  default = 30
}
