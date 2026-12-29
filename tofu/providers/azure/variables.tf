variable "location" {
  description = "Azure region (e.g. westeurope, germanywestcentral, eastus)"
  type        = string
  default     = "westeurope"
}

variable "resource_group_name" {
  description = "Resource group name for the backup instance"
  type        = string
  default     = "bifrost-backup-rg"
}

variable "vm_size" {
  description = "Azure VM size"
  type        = string
  default     = "Standard_B2s"
}

variable "admin_username" {
  description = "Admin Linux username"
  type        = string
  default     = "bifrost"
}

variable "ssh_public_key" {
  description = "SSH public key string (required by Azure Linux VM; set via TF_VAR_ssh_public_key)"
  type        = string
}

variable "cloud_init_file" {
  description = "Optional path to a custom cloud-init YAML file"
  type        = string
  default     = ""
}
