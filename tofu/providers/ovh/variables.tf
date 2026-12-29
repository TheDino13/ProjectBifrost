variable "service_name" {
  description = "ID of the OVHcloud Public Cloud project (set OVH_PROJECT_ID in .env)"
  type        = string
}

variable "region" {
  description = "OVHcloud region (e.g. GRA11, SBG5, WAW1, DE1)"
  type        = string
  default     = "GRA11"
}

variable "flavor_name" {
  description = "Instance flavor by name"
  type        = string
  default     = "b3-8"
}

variable "image_name" {
  description = "Operating system image by name (must support cloud-init)"
  type        = string
  default     = "Ubuntu 24.04"
}

variable "ssh_key_name" {
  description = "Name of an SSH key registered in the OVHcloud Public Cloud project"
  type        = string
  default     = "bifrost-key"
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file (defaults to cloud-init/init.yaml)"
  type        = string
  default     = ""
}
