# -----------------------------------------------------------------------------
# bootstrap/state-bucket-dr.tf - the Terraform state bucket for the DR region
# (Phase 7).
#
# What: fs-tfstate-<account>-us-west-2, configured exactly like the primary
#       state bucket (state-bucket.tf): versioned, SSE-S3, private,
#       BucketOwnerEnforced, old versions expire after 90 days, TLS-only,
#       prevent_destroy.
# Why:  the DR instances of the stacks (same code, region = us-west-2) keep
#       their state HERE, not in us-east-1. If us-east-1 is down, so is the
#       primary state bucket - a DR deploy that needs it can't run. Each
#       region's stacks only read state from their own region's bucket.
# Not replicated from us-east-1: the DR state describes DR resources only, so
#       nothing in the primary bucket is needed to rebuild in us-west-2.
# Cost: pennies a month. Persistent - never destroyed by the nightly teardown.
# -----------------------------------------------------------------------------
resource "aws_s3_bucket" "tfstate_dr" {
  #checkov:skip=CKV_AWS_144:This is the DR region's own state bucket; DR state is rebuilt in this region, not copied from another
  #checkov:skip=CKV_AWS_18:Access logging not needed for a single-user state bucket
  #checkov:skip=CKV2_AWS_62:Event notifications not needed for a state bucket
  #checkov:skip=CKV_AWS_145:SSE-S3 is sufficient here; avoids KMS key cost
  provider = aws.dr
  bucket   = "${local.state_bucket_name}-${var.dr_region}"

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id

  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 90
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "tfstate_dr" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.tfstate_dr.arn,
      "${aws_s3_bucket.tfstate_dr.arn}/*",
    ]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "tfstate_dr" {
  provider = aws.dr
  bucket   = aws_s3_bucket.tfstate_dr.id
  policy   = data.aws_iam_policy_document.tfstate_dr.json

  depends_on = [aws_s3_bucket_public_access_block.tfstate_dr]
}
