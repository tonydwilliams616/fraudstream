# -----------------------------------------------------------------------------
# 30-streaming/region.tf - which region this instance of the stack runs in (Phase 7).
#
# The same stack code runs in us-east-1 and, for DR, in us-west-2
# (scripts/tf-region.sh). Every terraform_remote_state lookup reads the state
# bucket of THIS region, so a DR instance never depends on the region it is
# recovering from. In the primary region the bucket name is unchanged, so its
# plan doesn't change.
# -----------------------------------------------------------------------------
locals {
  is_primary   = var.aws_region == var.primary_region
  state_bucket = local.is_primary ? "fs-tfstate-${var.aws_account_id}" : "fs-tfstate-${var.aws_account_id}-${var.aws_region}"
}
