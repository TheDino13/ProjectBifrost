terraform {
  required_version = ">= 1.6.0"
  required_providers {
    vultr = {
      source  = "vultr/vultr"
      version = "~> 2.23"
    }
  }
}

# Authentication via environment variable: VULTR_API_KEY
provider "vultr" {}

resource "vultr_firewall_group" "bifrost_backup" {
  description = "bifrost-backup-fw"
}

resource "vultr_firewall_rule" "http" {
  firewall_group_id = vultr_firewall_group.bifrost_backup.id
  protocol          = "tcp"
  ip_type           = "v4"
  subnet            = "0.0.0.0"
  subnet_size       = 0
  port              = "80"
}

resource "vultr_firewall_rule" "https" {
  firewall_group_id = vultr_firewall_group.bifrost_backup.id
  protocol          = "tcp"
  ip_type           = "v4"
  subnet            = "0.0.0.0"
  subnet_size       = 0
  port              = "443"
}

resource "vultr_instance" "bifrost_backup" {
  label             = "bifrost-backup"
  plan              = var.plan
  region            = var.region
  os_id             = var.os_id
  firewall_group_id = vultr_firewall_group.bifrost_backup.id
  ssh_key_ids       = var.ssh_key_id != "" ? [var.ssh_key_id] : []
  user_data         = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
}

output "backup_ip" {
  value       = vultr_instance.bifrost_backup.main_ip
  description = "Public IPv4 address of the Vultr backup instance"
}
