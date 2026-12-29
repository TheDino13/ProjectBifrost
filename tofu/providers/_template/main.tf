# Project Bifrost — Custom Provider Template
#
# Copy this directory to tofu/providers/<your-provider>/ and set BACKUP_PROVIDER=<your-provider>.
# Contract required by Bifrost orchestrator:
#   1. Read credentials from environment variables (never commit secrets).
#   2. Provision a backup VM running cloud-init (default: ../../../cloud-init/init.yaml).
#   3. Restrict inbound traffic to TCP 80 and 443 (provider firewall or ufw via cloud-init).
#   4. Export a single string output named `backup_ip` containing the public IPv4 address.

terraform {
  required_version = ">= 1.6.0"
  # required_providers {
  #   mycloud = {
  #     source  = "myorg/mycloud"
  #     version = "~> 1.0"
  #   }
  # }
}

# provider "mycloud" {}
#
# resource "mycloud_instance" "bifrost_backup" {
#   name      = "bifrost-backup"
#   region    = var.region
#   size      = var.size
#   user_data = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
# }

output "backup_ip" {
  value       = "203.0.113.1" # Replace with your provider's public IPv4 attribute
  description = "Public IPv4 address of the backup server"
}
