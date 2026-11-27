# Subscription-wide spending guard. Apply this FIRST and leave it in place:
# it outlives the AKS stack, so a forgotten `terraform destroy` still sends mail.
terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.0" }
  }
}

provider "azurerm" {
  features {}
}

variable "alert_emails" {
  description = "Extra addresses for alerts (TF_VAR_alert_emails='[\"a@b\"]'); never commit them. The Owner role is always mailed."
  type        = list(string)
  default     = []
}

variable "monthly_budget_usd" {
  type    = number
  default = 10
}

variable "start_date" {
  description = "First day of the current month, RFC3339 (budgets must start on the 1st)."
  type        = string
}

data "azurerm_subscription" "current" {}

resource "azurerm_consumption_budget_subscription" "guard" {
  name            = "sentinelops-guard"
  subscription_id = data.azurerm_subscription.current.id
  amount          = var.monthly_budget_usd
  time_grain      = "Monthly"

  time_period {
    start_date = var.start_date
  }

  # Mail at 50% and 90% of actual spend, and when the forecast crosses 100%.
  notification {
    enabled        = true
    threshold      = 50
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_emails = var.alert_emails
    contact_roles  = ["Owner"]
  }
  notification {
    enabled        = true
    threshold      = 90
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_emails = var.alert_emails
    contact_roles  = ["Owner"]
  }
  notification {
    enabled        = true
    threshold      = 100
    operator       = "GreaterThan"
    threshold_type = "Forecasted"
    contact_emails = var.alert_emails
    contact_roles  = ["Owner"]
  }
}
