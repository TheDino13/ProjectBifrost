terraform {
  required_version = ">= 1.6.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
}

# Authentication via GOOGLE_APPLICATION_CREDENTIALS or ADC
provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}

resource "google_compute_firewall" "bifrost_backup" {
  name    = "bifrost-backup-web"
  network = var.network

  allow {
    protocol = "tcp"
    ports    = ["80", "443"]
  }

  source_ranges = ["0.0.0.0/0"]
  target_tags   = ["bifrost-backup"]
}

resource "google_compute_instance" "bifrost_backup" {
  name         = "bifrost-backup"
  machine_type = var.machine_type
  zone         = var.zone
  tags         = ["bifrost-backup"]

  boot_disk {
    initialize_params {
      image = var.image
      size  = 20
    }
  }

  network_interface {
    network = var.network
    access_config {}
  }

  metadata = {
    user-data = file(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")
  }
}

output "backup_ip" {
  value       = google_compute_instance.bifrost_backup.network_interface[0].access_config[0].nat_ip
  description = "Public IPv4 address of the Google Compute Engine backup instance"
}
