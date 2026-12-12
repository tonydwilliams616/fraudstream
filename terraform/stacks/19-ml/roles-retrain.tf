# -----------------------------------------------------------------------------
# 19-ml/roles-retrain.tf - the role for the retrain check (Phase 6f).
#
# What the job does (python -m fraudstream.retrain check, every 15 minutes):
# reads retrain requests from the queue the drift alarm feeds, and once enough
# post-drift days have matured, builds live/vN from the scored archive and the
# chargeback feed, then starts the training pipeline on it.
# What its role may do, and nothing more:
#   - receive / delete / put back messages on the one retrain-request queue
#   - read the scored archive and the chargeback feed
#   - read the reference dataset (transactions/*: cards and shops)
#   - list and WRITE only live/* in the datasets bucket (new versions; the code
#     never overwrites, and S3 refuses existing keys with If-None-Match)
#   - start and list executions of the one training pipeline
# What it can't do: change or approve models, deploy, write anywhere else.
# Why a separate role from the drift check: the drift check stays read-only
# (it measures, it doesn't act). Acting is this job's, so the extra rights
# live here, where they're easy to see and review.
# The queue itself is in 35-apps (ephemeral); its name is fixed here so this
# persistent role can point at it before it exists.
# -----------------------------------------------------------------------------
locals {
  retrain_check_family = "${local.name}-retrain-check"
  retrain_queue_name   = "${local.name}-retrain-requests"
  retrain_queue_arn    = "arn:aws:sqs:${var.aws_region}:${var.aws_account_id}:${local.retrain_queue_name}"
}

resource "aws_iam_role" "retrain_check" {
  name               = "${local.name}-retrain-check${local.suffix}"
  description        = "Retrain check: builds live/vN once post-drift labels mature and starts the training pipeline"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "retrain_check" {
  statement {
    sid       = "RetrainRequests"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
    resources = [local.retrain_queue_arn]
  }

  statement {
    sid       = "ListArchiveAndLabels"
    actions   = ["s3:ListBucket"]
    resources = [local.buckets["scored"]]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["scored/*", "${local.chargebacks_prefix}/*"]
    }
  }

  statement {
    sid     = "ReadArchiveAndLabels"
    actions = ["s3:GetObject"]
    resources = [
      "${local.buckets["scored"]}/scored/*",
      "${local.buckets["scored"]}/${local.chargebacks_prefix}/*",
    ]
  }

  statement {
    sid       = "ReadReferenceDataset"
    actions   = ["s3:GetObject"]
    resources = ["${local.buckets["datasets"]}/transactions/*"]
  }

  statement {
    sid       = "ListLiveDatasets"
    actions   = ["s3:ListBucket"]
    resources = [local.buckets["datasets"]]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["live/*"]
    }
  }

  statement {
    sid       = "PublishLiveDatasets"
    actions   = ["s3:PutObject"]
    resources = ["${local.buckets["datasets"]}/live/*"]
  }

  statement {
    sid       = "StartRetrain"
    actions   = ["sagemaker:StartPipelineExecution", "sagemaker:ListPipelineExecutions"]
    resources = ["${local.sagemaker_arn}:pipeline/${local.pipeline_name}"]
  }
}

resource "aws_iam_role_policy" "retrain_check" {
  name   = "retrain-check"
  role   = aws_iam_role.retrain_check.id
  policy = data.aws_iam_policy_document.retrain_check.json
}
