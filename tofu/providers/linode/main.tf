terraform {
  required_version = ">= 1.6.0"
  required_providers {
    linode = {
      source  = "linode/linode"
      version = "~> 4.11"
    }
  }
}

# Authentication via environment variable: LINODE_TOKEN
provider "linode" {}

resource "linode_instance" "bifrost_backup" {
  label           = "bifrost-backup"
  region          = var.region
  type            = var.instance_type
  image           = var.image
  authorized_keys = var.ssh_public_key != "" ? [var.ssh_public_key] : []

  metadata {
    user_data = filebase64(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
  }
}

resource "linode_firewall" "bifrost_backup" {
  label           = "bifrost-backup-fw"
  inbound_policy  = "DROP"
  outbound_policy = "ACCEPT"
  linodes         = [linode_instance.bifrost_backup.id]

  inbound {
    label    = "allow-http"
    action   = "ACCEPT"
    protocol = "TCP"
    ports    = "80"
    ipv4     = ["0.0.0.0/0"]
    ipv6     = ["::/0"]
  }

  inbound {
    label    = "allow-https"
    action   = "ACCEPT"
    protocol = "TCP"
    ports    = "443"
    ipv4     = ["0.0.0.0/0"]
    ipv6     = ["::/0"]
  }
}

output "backup_ip" {
  value       = linode_instance.bifrost_backup.ip_address
  description = "Public IPv4 address of the Akamai/Linode backup instance"
}
