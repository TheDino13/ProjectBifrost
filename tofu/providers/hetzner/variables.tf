variable "location" {
  description = "Hetzner Cloud location (fsn1, nbg1, hel1, ash, hil, sin)"
  type        = string
  default     = "fsn1"
}

variable "server_type" {
  description = "Hetzner Cloud server type (e.g. cx22, cpx11, cax11)"
  type        = string
  default     = "cx22"
}

variable "image" {
  description = "Operating system image slug"
  type        = string
  default     = "ubuntu-24.04"
}

variable "ssh_key_name" {
  description = "Optional SSH key name registered in Hetzner Cloud"
  type        = string
  default     = ""
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
