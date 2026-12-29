terraform {
  required_version = ">= 1.6.0"
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.49"
    }
  }
}

# Authentication via environment variable: HCLOUD_TOKEN
provider "hcloud" {}

resource "hcloud_firewall" "bifrost_backup" {
  name = "bifrost-backup-fw"

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "80"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "443"
    source_ips = ["0.0.0.0/0", "::/0"]
  }

  rule {
    direction  = "in"
    protocol   = "icmp"
    source_ips = ["0.0.0.0/0", "::/0"]
  }
}

resource "hcloud_server" "bifrost_backup" {
  name         = "bifrost-backup"
  server_type  = var.server_type
  image        = var.image
  location     = var.location
  ssh_keys     = var.ssh_key_name != "" ? [var.ssh_key_name] : []
  firewall_ids = [hcloud_firewall.bifrost_backup.id]
  user_data    = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")

  public_net {
    ipv4_enabled = true
    ipv6_enabled = true
  }
}

output "backup_ip" {
  value       = hcloud_server.bifrost_backup.ipv4_address
  description = "Public IPv4 address of the Hetzner Cloud backup server"
}
