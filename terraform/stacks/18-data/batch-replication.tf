# -----------------------------------------------------------------------------
# 18-data/batch-replication.tf - the role for the one-off backfill of objects
# that existed before cross-region replication was switched on (Phase 7).
#
# What: fs-s3-batch-replication, assumed by S3 Batch Operations. It may build
#       the list of objects to copy (from each replicated bucket's replication
#       configuration), start replication of those objects, and write a
#       completion report to fs-artefacts under dr/batch-replication/.
# Why:  a replication rule only copies NEW writes. v9's artefacts, the datasets
#       and the existing archive were written before the rule, so they need a
#       Batch Replication job, run once by scripts/ops/backfill_replication.sh.
#       The job itself is an action, not a lasting resource, so it lives in a
#       script; only the role (which must exist first) is in Terraform.
# Separate from fs-s3-replication: a different service assumes it and it needs
#       different rights, so the always-on replication role stays minimal.
# Stack type: PERSISTENT. Cost: $0 (IAM). Each job costs ~$0.25 + $1 per
#       million objects, paid only when the script runs.
# -----------------------------------------------------------------------------
locals {
  batch_report_prefix = "dr/batch-replication"
}

data "aws_iam_policy_document" "batch_replication_trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["batchoperations.s3.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.aws_account_id]
    }
  }
}

resource "aws_iam_role" "batch_replication" {
  name               = "${var.project_name}-s3-batch-replication"
  description        = "Assumed by S3 Batch Operations to copy pre-existing objects to ${var.dr_region}"
  assume_role_policy = data.aws_iam_policy_document.batch_replication_trust.json
}

data "aws_iam_policy_document" "batch_replication" {
  # Build the object list from each bucket's replication configuration
  statement {
    sid       = "GenerateManifest"
    actions   = ["s3:GetReplicationConfiguration", "s3:PutInventoryConfiguration"]
    resources = [for k in keys(local.replicated) : module.bucket[k].arn]
  }

  # Push each listed object through the existing replication rule
  statement {
    sid       = "InitiateReplication"
    actions   = ["s3:InitiateReplication"]
    resources = [for k in keys(local.replicated) : "${module.bucket[k].arn}/*"]
  }

  # Write the completion report (one CSV line per object and its result)
  statement {
    sid       = "WriteReport"
    actions   = ["s3:PutObject"]
    resources = ["${module.bucket["artefacts"].arn}/${local.batch_report_prefix}/*"]
  }
}

resource "aws_iam_role_policy" "batch_replication" {
  name   = "backfill-to-${var.dr_region}"
  role   = aws_iam_role.batch_replication.id
  policy = data.aws_iam_policy_document.batch_replication.json
}
