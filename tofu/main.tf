terraform {
  required_version = ">= 1.6.0"
  required_providers {
    ovh = {
      source  = "ovh/ovh"
      version = "~> 2.26"
    }
  }
}

# Credentials come from the environment: OVH_ENDPOINT, OVH_APPLICATION_KEY,
# OVH_APPLICATION_SECRET and OVH_CONSUMER_KEY are read by the provider itself.
provider "ovh" {}

# Flavor and image are looked up by their human-readable names in the chosen region.
data "ovh_cloud_project_flavors" "backup" {
  service_name = var.service_name
  region       = var.region
  name_filter  = var.flavor_name
}

data "ovh_cloud_project_images" "backup" {
  service_name = var.service_name
  region       = var.region
}

locals {
  flavor_ids = [for f in data.ovh_cloud_project_flavors.backup.flavors : f.id if f.name == var.flavor_name && f.available]
  image_ids  = [for i in data.ovh_cloud_project_images.backup.images : i.id if i.name == var.image_name && i.status == "active"]
}

# OVHcloud has no firewall resource for instances on the public network, so the filter
# (only tcp 80, tcp 443 and ping) is applied on the server itself by cloud-init (ufw).
resource "ovh_cloud_project_instance" "bifrost_backup" {
  service_name   = var.service_name
  region         = var.region
  name           = "bifrost-backup"
  billing_period = "hourly"
  user_data      = file("${path.module}/../cloud-init/init.yaml")

  flavor {
    flavor_id = local.flavor_ids[0]
  }

  boot_from {
    image_id = local.image_ids[0]
  }

  network {
    public = true
  }

  # Optional key for debugging; the host firewall still blocks port 22
  ssh_key {
    name = var.ssh_key_name
  }

  lifecycle {
    precondition {
      condition     = length(local.flavor_ids) > 0
      error_message = "Flavor ${var.flavor_name} is not available in region ${var.region}. List flavors: bifrostctl config check"
    }
    precondition {
      condition     = length(local.image_ids) > 0
      error_message = "Image ${var.image_name} was not found in region ${var.region}."
    }
  }
}

output "backup_ip" {
  value       = one([for a in ovh_cloud_project_instance.bifrost_backup.addresses : a.ip if a.version == 4])
  description = "Public IPv4 address of the OVHcloud backup server"
}
