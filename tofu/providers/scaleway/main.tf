terraform {
  required_version = ">= 1.6.0"
  required_providers {
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.48"
    }
  }
}

# Authentication via SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID
provider "scaleway" {
  zone = var.zone
}

resource "scaleway_instance_ip" "bifrost_backup" {
  zone = var.zone
}

resource "scaleway_instance_security_group" "bifrost_backup" {
  name                    = "bifrost-backup-sg"
  zone                    = var.zone
  inbound_default_policy  = "drop"
  outbound_default_policy = "accept"

  inbound_rule {
    action = "accept"
    port   = 80
  }

  inbound_rule {
    action = "accept"
    port   = 443
  }
}

resource "scaleway_instance_server" "bifrost_backup" {
  name              = "bifrost-backup"
  type              = var.instance_type
  image             = var.image
  zone              = var.zone
  ip_id             = scaleway_instance_ip.bifrost_backup.id
  security_group_id = scaleway_instance_security_group.bifrost_backup.id

  user_data = {
    cloud-init = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
  }
}

output "backup_ip" {
  value       = scaleway_instance_ip.bifrost_backup.address
  description = "Public IPv4 address of the Scaleway backup instance"
}
