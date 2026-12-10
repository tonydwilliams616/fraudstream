# -----------------------------------------------------------------------------
# 18-data/replication.tf - copies the data buckets to the DR region (Phase 7).
#
# What: for every bucket with replicate = true, a twin bucket in us-west-2
#       (fs-<name>-<account>-us-west-2, same baseline via modules/s3-bucket)
#       and an S3 Cross-Region Replication rule from the source to the twin.
#       One IAM role (fs-s3-replication) that S3 assumes to do the copying.
# Why:  if us-east-1 is lost, a restore in us-west-2 needs the datasets, the
#       model artefacts (to re-register the last known-good model) and the
#       scored archive (to replay events). MSK is lost with its region, so S3
#       copies are the only way to bring data across.
# What is NOT copied:
#   - objects that existed before the rule was enabled: CRR only copies new
#     writes. Existing objects are copied once by S3 Batch Replication
#     (a separate one-off job with its own role).
#   - delete markers: a delete in us-east-1 (by a person or a bad script)
#     leaves the DR copy intact.
#   - lifecycle expiry: each replica bucket has its own rules, the same as its
#     source (scored expires after 90 days; datasets and artefacts are kept).
# Storage class STANDARD: archive files are ~50 KB, and STANDARD_IA bills every
#       object as at least 128 KB for at least 30 days, so IA would cost more.
# RPO: most objects arrive within minutes; no SLA without Replication Time
#       Control (not enabled - a cost choice recorded in docs/DR.md).
# Stack type: PERSISTENT. Cost: replica storage $0.023/GB-month + $0.02/GB to
#       copy across regions - pennies at this project's size.
# -----------------------------------------------------------------------------
locals {
  replicated = { for k, v in var.buckets : k => v if v.replicate }
}

module "replica" {
  source   = "../../modules/s3-bucket"
  for_each = local.replicated

  providers = {
    aws = aws.dr
  }

  name            = "${var.project_name}-${each.key}-${var.aws_account_id}-${var.dr_region}"
  purpose         = "DR replica of ${var.project_name}-${each.key} in ${var.dr_region}"
  expire_days     = each.value.expire_days
  noncurrent_days = var.noncurrent_days
}

data "aws_iam_policy_document" "replication_trust" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.aws_account_id]
    }
  }
}

resource "aws_iam_role" "replication" {
  name               = "${var.project_name}-s3-replication"
  description        = "Assumed by S3 to copy the data buckets to ${var.dr_region}"
  assume_role_policy = data.aws_iam_policy_document.replication_trust.json
}

data "aws_iam_policy_document" "replication" {
  # Read the replication rules and list the source buckets
  statement {
    sid       = "SourceBuckets"
    actions   = ["s3:GetReplicationConfiguration", "s3:ListBucket"]
    resources = [for k in keys(local.replicated) : module.bucket[k].arn]
  }

  # Read the object versions to copy
  statement {
    sid = "SourceObjects"
    actions = [
      "s3:GetObjectVersionForReplication",
      "s3:GetObjectVersionAcl",
      "s3:GetObjectVersionTagging",
    ]
    resources = [for k in keys(local.replicated) : "${module.bucket[k].arn}/*"]
  }

  # Write the copies into the replica buckets only
  statement {
    sid       = "ReplicaObjects"
    actions   = ["s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"]
    resources = [for k in keys(local.replicated) : "${module.replica[k].arn}/*"]
  }
}

resource "aws_iam_role_policy" "replication" {
  name   = "replicate-to-${var.dr_region}"
  role   = aws_iam_role.replication.id
  policy = data.aws_iam_policy_document.replication.json
}

resource "aws_s3_bucket_replication_configuration" "this" {
  for_each = local.replicated

  bucket = module.bucket[each.key].id
  role   = aws_iam_role.replication.arn

  rule {
    id     = "to-${var.dr_region}"
    status = "Enabled"

    filter {} # the whole bucket

    # Deletes stay in us-east-1: the DR copy survives an accidental delete
    delete_marker_replication {
      status = "Disabled"
    }

    destination {
      bucket        = module.replica[each.key].arn
      storage_class = "STANDARD"
    }
  }

  # Both buckets must have versioning on before a rule can be created
  depends_on = [module.bucket, module.replica, aws_iam_role_policy.replication]
}
