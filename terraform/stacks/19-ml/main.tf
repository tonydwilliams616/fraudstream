# -----------------------------------------------------------------------------
# 19-ml/main.tf - shared names, inputs from 18-data, and the model registry.
#
# Model package group: the Model Registry's "catalogue" for this model. Every
# candidate model is registered here as a numbered version with its metrics
# and an approval status (PendingManualApproval -> Approved / Rejected). The
# evaluation gate (Phase 3) registers candidates; only an Approved version is
# deployed. The group is just a record - the model files stay in the
# artefacts bucket, and each version points at its model.tar.gz.
#
# Per region (Phase 7): the same stack runs in us-east-1 and, for DR, in
# us-west-2 (scripts/tf-region.sh). Outside the primary region:
#   - IAM role names get a "-<region>" suffix (IAM is global; the names would
#     clash). In the primary region the suffix is empty, so nothing changes.
#   - the buckets are the DR replicas (fs-<name>-<account>-<region>), found by
#     name: 18-data's state lives in us-east-1, and a DR stack must never read
#     state from the region it is recovering from.
#   - the promotion rule (approval -> GitHub PR) is off; see promotion.tf.
# -----------------------------------------------------------------------------
data "terraform_remote_state" "data" {
  count   = local.is_primary ? 1 : 0 # DR reads nothing from us-east-1
  backend = "s3"

  config = {
    bucket = "fs-tfstate-831547420318"
    key    = "18-data/terraform.tfstate"
    region = var.aws_region
  }
}

locals {
  name       = var.project_name
  is_primary = var.aws_region == var.primary_region
  suffix     = local.is_primary ? "" : "-${var.aws_region}" # for global (IAM) names

  # datasets, artefacts, scored, capture. In DR: the replicas, by name (capture
  # isn't replicated - the DR endpoint runs without data capture, so that ARN
  # names a bucket that doesn't exist and is never used).
  buckets = local.is_primary ? data.terraform_remote_state.data[0].outputs.bucket_arns : {
    for b in ["datasets", "artefacts", "scored", "capture"] :
    b => "arn:aws:s3:::${local.name}-${b}-${var.aws_account_id}-${var.aws_region}"
  }

  xgboost_image_account = var.xgboost_image_accounts[var.aws_region]

  # Fixed names the ephemeral stacks will use (see variables.tf for why).
  msk_cluster_name = "${local.name}-msk"
  endpoint_name    = "${local.name}-fraud"
  consumer_group   = "${local.name}-scorer"

  # Runtime flag the simulator reads every minute for its drift scenario
  # (created by 35-apps, so the nightly teardown resets it to "none").
  drift_parameter_name = "/${local.name}/simulator/drift"

  # Where the simulator's chargeback feed (delayed fraud labels) is written, in
  # the scored bucket: same 90-day expiry as the archive it's joined with.
  chargebacks_prefix = "labels/chargebacks"

  # MSK IAM resource ARNs. The "*" is the cluster's random ID, which changes on
  # every rebuild; the cluster NAME and topic/group names are fixed.
  kafka_arn_prefix = "arn:aws:kafka:${var.aws_region}:${var.aws_account_id}"
  kafka_cluster    = "${local.kafka_arn_prefix}:cluster/${local.msk_cluster_name}/*"
  kafka_topic      = { for k, t in var.kafka_topics : k => "${local.kafka_arn_prefix}:topic/${local.msk_cluster_name}/*/${t}" }
  kafka_group      = "${local.kafka_arn_prefix}:group/${local.msk_cluster_name}/*/${local.consumer_group}"
}

resource "aws_sagemaker_model_package_group" "fraud" {
  model_package_group_name        = "${local.name}-fraud-detection"
  model_package_group_description = "Card-fraud XGBoost models. Candidates are registered by the evaluation gate; only Approved versions are deployed."
}
