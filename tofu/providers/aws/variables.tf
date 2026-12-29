variable "region" {
  description = "AWS region for the backup instance (must differ from primary region/cloud)"
  type        = string
  default     = "eu-central-1"
}

variable "instance_type" {
  description = "EC2 instance type"
  type        = string
  default     = "t3.small"
}

variable "ami_id" {
  description = "Optional AMI ID override (defaults to latest Ubuntu 24.04 LTS)"
  type        = string
  default     = ""
}

variable "ssh_key_name" {
  description = "Optional EC2 key pair name"
  type        = string
  default     = ""
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
