# SentinelOps on AKS: the smallest setup that runs the same manifests as k3s.
# Free-tier control plane, one small node, a Basic registry for the two images.
# Meant to be applied for a demo and destroyed the same day.
terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.0" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

provider "azurerm" {
  features {}
}

variable "location" {
  # Azure for Students only allows italynorth, austriaeast, switzerlandnorth, norwayeast,
  # francecentral (policy), and blocks the B-series there; austriaeast has DS2_v2_Promo + quota.
  description = "Student subscriptions often allow only a few regions; check before apply."
  type        = string
  default     = "austriaeast"
}

variable "node_size" {
  type    = string
  default = "Standard_DS2_v2_Promo" # 2 vCPU / 7 GiB; B2s is "NotAvailableForSubscription" on student subs
}

locals {
  tags = { project = "sentinelops", lifetime = "demo-destroy-same-day" }
}

resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

resource "azurerm_resource_group" "rg" {
  name     = "rg-sentinelops"
  location = var.location
  tags     = local.tags
}

resource "azurerm_container_registry" "acr" {
  name                = "sentinelops${random_string.suffix.result}" # globally unique, alphanumeric
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  sku                 = "Basic"
  admin_enabled       = false
  tags                = local.tags
}

resource "azurerm_kubernetes_cluster" "aks" {
  name                = "aks-sentinelops"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  dns_prefix          = "sentinelops"
  sku_tier            = "Free"
  tags                = local.tags

  default_node_pool {
    name                        = "system"
    node_count                  = 1
    vm_size                     = var.node_size
    os_disk_size_gb             = 30
    os_disk_type                = "Ephemeral" # lives on the VM cache (86 GiB on DS2_v2): no managed-disk charge
    temporary_name_for_rotation = "systmp"
  }

  identity {
    type = "SystemAssigned"
  }

  network_profile {
    network_plugin = "azure"
    network_policy = "azure"
  }
}

# Let the node pull images from the registry without any stored password.
resource "azurerm_role_assignment" "pull" {
  scope                            = azurerm_container_registry.acr.id
  role_definition_name             = "AcrPull"
  principal_id                     = azurerm_kubernetes_cluster.aks.kubelet_identity[0].object_id
  skip_service_principal_aad_check = true
}

output "acr_login_server" {
  value = azurerm_container_registry.acr.login_server
}

output "resource_group" {
  value = azurerm_resource_group.rg.name
}

output "cluster_name" {
  value = azurerm_kubernetes_cluster.aks.name
}
