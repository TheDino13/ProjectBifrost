variable "service_name" {
  description = "ID of the OVHcloud Public Cloud project (Public Cloud -> project -> settings; set OVH_PROJECT_ID in .env)"
  type        = string
}

variable "region" {
  description = "OVHcloud region of the backup server (e.g. GRA11 Gravelines, SBG5 Strasbourg, WAW1 Warsaw, DE1 Frankfurt)"
  type        = string
  default     = "GRA11"
}

variable "flavor_name" {
  description = "Instance flavor (size) by name. Check that it exists in the region with: bifrostctl config check"
  type        = string
  default     = "b3-8"
}

variable "image_name" {
  description = "Operating system image by name (must support cloud-init)"
  type        = string
  default     = "Ubuntu 24.04"
}

variable "ssh_key_name" {
  description = "Name of an SSH key registered in the Public Cloud project (required by the OVH API; port 22 stays closed by the host firewall)"
  type        = string
  default     = "bifrost-key"
}
