terraform {
  required_version = ">= 1.6.0"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.16"
    }
  }
}

# Authentication via ARM_CLIENT_ID, ARM_CLIENT_SECRET, ARM_SUBSCRIPTION_ID, ARM_TENANT_ID
provider "azurerm" {
  features {}
}

resource "azurerm_resource_group" "bifrost_backup" {
  name     = var.resource_group_name
  location = var.location
}

resource "azurerm_virtual_network" "bifrost_backup" {
  name                = "bifrost-backup-vnet"
  address_space       = ["10.90.0.0/16"]
  location            = azurerm_resource_group.bifrost_backup.location
  resource_group_name = azurerm_resource_group.bifrost_backup.name
}

resource "azurerm_subnet" "bifrost_backup" {
  name                 = "bifrost-backup-subnet"
  resource_group_name  = azurerm_resource_group.bifrost_backup.name
  virtual_network_name = azurerm_virtual_network.bifrost_backup.name
  address_prefixes     = ["10.90.1.0/24"]
}

resource "azurerm_public_ip" "bifrost_backup" {
  name                = "bifrost-backup-ip"
  location            = azurerm_resource_group.bifrost_backup.location
  resource_group_name = azurerm_resource_group.bifrost_backup.name
  allocation_method   = "Static"
  sku                 = "Standard"
}

resource "azurerm_network_security_group" "bifrost_backup" {
  name                = "bifrost-backup-nsg"
  location            = azurerm_resource_group.bifrost_backup.location
  resource_group_name = azurerm_resource_group.bifrost_backup.name

  security_rule {
    name                       = "AllowHTTP"
    priority                   = 100
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "80"
    source_address_prefix      = "*"
    destination_address_prefix = "*"
  }

  security_rule {
    name                       = "AllowHTTPS"
    priority                   = 110
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "443"
    source_address_prefix      = "*"
    destination_address_prefix = "*"
  }
}

resource "azurerm_network_interface" "bifrost_backup" {
  name                = "bifrost-backup-nic"
  location            = azurerm_resource_group.bifrost_backup.location
  resource_group_name = azurerm_resource_group.bifrost_backup.name

  ip_configuration {
    name                          = "public"
    subnet_id                     = azurerm_subnet.bifrost_backup.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.bifrost_backup.id
  }
}

resource "azurerm_network_interface_security_group_association" "bifrost_backup" {
  network_interface_id      = azurerm_network_interface.bifrost_backup.id
  network_security_group_id = azurerm_network_security_group.bifrost_backup.id
}

resource "azurerm_linux_virtual_machine" "bifrost_backup" {
  name                = "bifrost-backup"
  resource_group_name = azurerm_resource_group.bifrost_backup.name
  location            = azurerm_resource_group.bifrost_backup.location
  size                = var.vm_size
  admin_username      = var.admin_username
  network_interface_ids = [
    azurerm_network_interface.bifrost_backup.id,
  ]
  custom_data = filebase64(var.cloud_init_file != "" ? var.cloud_init_file : "${path.module}/../../../cloud-init/init.yaml")

  admin_ssh_key {
    username   = var.admin_username
    public_key = var.ssh_public_key
  }

  os_disk {
    caching              = "ReadWrite"
    storage_account_type = "Standard_LRS"
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }
}

output "backup_ip" {
  value       = azurerm_public_ip.bifrost_backup.ip_address
  description = "Public IPv4 address of the Azure backup virtual machine"
}
