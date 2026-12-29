variable "zone" {
  description = "Scaleway availability zone (e.g. fr-par-1, nl-ams-1, pl-waw-1)"
  type        = string
  default     = "fr-par-1"
}

variable "instance_type" {
  description = "Scaleway instance commercial type"
  type        = string
  default     = "DEV1-S"
}

variable "image" {
  description = "Operating system image label"
  type        = string
  default     = "ubuntu_noble"
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
