terraform {
  required_version = ">= 1.6.0"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "~> 2.40"
    }
  }
}

# Authentication via environment variable: DIGITALOCEAN_TOKEN
provider "digitalocean" {}

resource "digitalocean_droplet" "bifrost_backup" {
  name      = "bifrost-backup"
  region    = var.region
  size      = var.size
  image     = var.image
  ssh_keys  = var.ssh_key_fingerprint != "" ? [var.ssh_key_fingerprint] : []
  user_data = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
}

resource "digitalocean_firewall" "bifrost_backup" {
  name        = "bifrost-backup-fw"
  droplet_ids = [digitalocean_droplet.bifrost_backup.id]

  inbound_rule {
    protocol         = "tcp"
    port_range       = "80"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }

  inbound_rule {
    protocol         = "tcp"
    port_range       = "443"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }

  inbound_rule {
    protocol         = "icmp"
    source_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "tcp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "udp"
    port_range            = "1-65535"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }

  outbound_rule {
    protocol              = "icmp"
    destination_addresses = ["0.0.0.0/0", "::/0"]
  }
}

output "backup_ip" {
  value       = digitalocean_droplet.bifrost_backup.ipv4_address
  description = "Public IPv4 address of the DigitalOcean backup droplet"
}
