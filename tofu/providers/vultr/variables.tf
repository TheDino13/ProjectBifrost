variable "region" {
  description = "Vultr region code (e.g. fra, ams, ewr, sgp)"
  type        = string
  default     = "fra"
}

variable "plan" {
  description = "Vultr instance plan ID"
  type        = string
  default     = "vc2-1c-2gb"
}

variable "os_id" {
  description = "Vultr OS ID (2284 = Ubuntu 24.04 LTS x64)"
  type        = number
  default     = 2284
}

variable "ssh_key_id" {
  description = "Optional Vultr SSH key ID"
  type        = string
  default     = ""
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
