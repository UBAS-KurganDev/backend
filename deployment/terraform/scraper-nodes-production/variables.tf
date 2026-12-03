variable "folder_id" {
  description = "Yandex Cloud folder for scraper VMs and their security group."
  type        = string
}

variable "subnet_id" {
  description = "Existing subnet in the worker VPC with outbound internet through a NAT gateway."
  type        = string
  nullable    = false

  validation {
    condition     = length(trimspace(var.subnet_id)) > 0
    error_message = "subnet_id must not be empty."
  }
}

variable "node_service_account_id" {
  description = "Existing service account with registry pull access for the scraper VMs."
  type        = string
  nullable    = false

  validation {
    condition     = length(trimspace(var.node_service_account_id)) > 0
    error_message = "node_service_account_id must not be empty."
  }
}

variable "node_count" {
  description = "Desired number of scraper VMs."
  type        = number
  nullable    = false
}

variable "node_token" {
  description = "Shared node token; must match the worker environment."
  type        = string
  sensitive   = true
  nullable    = false
}

variable "node_allowed_cidrs" {
  description = "IPv4 CIDRs of the production worker allowed to call the node API."
  type        = list(string)
  nullable    = false

  validation {
    condition = length(var.node_allowed_cidrs) > 0 && alltrue([
      for cidr in var.node_allowed_cidrs :
      can(cidrnetmask(cidr)) && !endswith(cidr, "/0")
    ])
    error_message = "Specify one or more restricted IPv4 CIDRs for the worker."
  }
}
