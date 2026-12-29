variable "project_id" {
  description = "Google Cloud project ID (TF_VAR_project_id)"
  type        = string
}

variable "region" {
  description = "GCP region"
  type        = string
  default     = "europe-west3"
}

variable "zone" {
  description = "GCP zone"
  type        = string
  default     = "europe-west3-a"
}

variable "machine_type" {
  description = "Compute Engine machine type"
  type        = string
  default     = "e2-small"
}

variable "image" {
  description = "Boot disk image family"
  type        = string
  default     = "ubuntu-os-cloud/ubuntu-2404-lts-amd64"
}

variable "network" {
  description = "VPC network name"
  type        = string
  default     = "default"
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
