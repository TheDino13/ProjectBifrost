variable "region" {
  description = "Target region for the backup server"
  type        = string
  default     = "eu-central"
}

variable "size" {
  description = "Instance size / flavor"
  type        = string
  default     = "small"
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
