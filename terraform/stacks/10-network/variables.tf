# -----------------------------------------------------------------------------
# 10-network/variables.tf - address space, availability zones and log retention.
#
# Why AZ IDs, not names: "us-east-1a" points at a different physical zone in
# every AWS account, but an AZ ID (use1-az1) is the same zone for everyone.
# AWS documents service limits by AZ ID - for example, MSK brokers can't be
# placed in use1-az3 - so pinning IDs is what makes the choice reliable.
# Why a fixed slot per AZ: each AZ's subnet ranges are worked out from its slot
# number. If they came from its position in a list instead, reordering the list
# would hand every AZ different ranges and Terraform would replace the subnets
# (and everything in them). A slot never moves; a new AZ takes an unused slot.
# Per region (Phase 7): the same stack runs in us-east-1 and, for DR, in
# us-west-2 - vpc_cidr and az_slots are maps keyed by region, so the DR
# instance only needs aws_region = us-west-2 (scripts/tf-region.sh).
# -----------------------------------------------------------------------------
variable "project_name" {
  description = "Short prefix used for naming resources (fs = fraudstream)."
  type        = string
  default     = "fs"
}

variable "aws_region" {
  description = "AWS region this instance of the stack runs in (us-east-1, or us-west-2 for DR)."
  type        = string
  default     = "us-east-1"
}

variable "primary_region" {
  description = "The main region. Elsewhere, global names (IAM roles) get a region suffix so the two instances don't clash."
  type        = string
  default     = "us-east-1"
}

variable "aws_account_id" {
  description = "The fraudstream-dev account ID. The provider refuses to run against any other account."
  type        = string
  default     = "831547420318"
}

variable "vpc_cidr" {
  description = "VPC address range per region - each must be a /16. The DR region gets a different, non-overlapping range so the two VPCs could be peered."
  type        = map(string)
  default = {
    "us-east-1" = "10.40.0.0/16"
    "us-west-2" = "10.41.0.0/16"
  }

  # The subnet layout in main.tf (/24s and /20s) is sized for a /16.
  validation {
    condition     = alltrue([for cidr in values(var.vpc_cidr) : can(cidrnetmask(cidr)) && endswith(cidr, "/16")])
    error_message = "Each vpc_cidr must be a valid IPv4 /16, e.g. 10.40.0.0/16."
  }
}

variable "az_slots" {
  description = "Per region: AZ ID -> fixed slot number (0-5) that decides its subnet ranges. Exactly three AZs, one MSK broker each; use1-az3 is excluded because MSK can't place brokers there."
  type        = map(map(number))
  default = {
    "us-east-1" = {
      "use1-az1" = 0
      "use1-az2" = 1
      "use1-az4" = 2
    }
    "us-west-2" = {
      "usw2-az1" = 0
      "usw2-az2" = 1
      "usw2-az3" = 2
    }
  }

  validation {
    condition     = alltrue([for slots in values(var.az_slots) : length(slots) == 3])
    error_message = "Provide exactly three AZs per region (one per MSK broker)."
  }

  # Slots 0-5 fit the layout: data /24s use 10.40.10-15.x, below the first app
  # /20 at 10.40.16.0. Each AZ needs its own slot.
  validation {
    condition = (
      alltrue([for slots in values(var.az_slots) : alltrue([for slot in values(slots) : slot >= 0 && slot <= 5 && floor(slot) == slot])]) &&
      alltrue([for slots in values(var.az_slots) : length(distinct(values(slots))) == length(slots)])
    )
    error_message = "Each AZ needs a different whole-number slot between 0 and 5."
  }
}

variable "flow_log_retention_days" {
  description = "How long VPC flow logs are kept in CloudWatch Logs."
  type        = number
  default     = 14
}
