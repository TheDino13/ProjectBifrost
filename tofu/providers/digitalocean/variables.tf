variable "region" {
  description = "DigitalOcean region slug (e.g. fra1, ams3, nyc3, sgp1)"
  type        = string
  default     = "fra1"
}

variable "size" {
  description = "Droplet size slug (e.g. s-1vcpu-1gb, s-2vcpu-2gb)"
  type        = string
  default     = "s-1vcpu-2gb"
}

variable "image" {
  description = "Droplet image slug"
  type        = string
  default     = "ubuntu-24-04-x64"
}

variable "ssh_key_fingerprint" {
  description = "Optional SSH key ID or fingerprint registered in DigitalOcean"
  type        = string
  default     = ""
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
