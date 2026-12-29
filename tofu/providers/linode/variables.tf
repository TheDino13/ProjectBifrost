variable "region" {
  description = "Linode region (e.g. eu-central, us-east, ap-south)"
  type        = string
  default     = "eu-central"
}

variable "instance_type" {
  description = "Linode plan type"
  type        = string
  default     = "g6-nanode-1"
}

variable "image" {
  description = "Linode OS image ID"
  type        = string
  default     = "linode/ubuntu24.04"
}

variable "ssh_public_key" {
  description = "Optional SSH public key string"
  type        = string
  default     = ""
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
