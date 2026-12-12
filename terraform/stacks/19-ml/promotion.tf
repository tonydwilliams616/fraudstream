# -----------------------------------------------------------------------------
# 19-ml/promotion.tf - approving a model opens its promotion PR (Phase 6g-2).
#
# What: when a version in fs-fraud-detection becomes Approved in the Model
#       Registry, SageMaker emits a "SageMaker Model Package State Change"
#       event. This rule catches it and EventBridge calls GitHub's
#       repository_dispatch API (an EventBridge API destination) with
#         {"event_type": "model-approved", "client_payload": {"version": "<N>"}}
#       which starts the "Promote model" workflow (promote-model.yml): it checks
#       the approval again, rewrites model.auto.tfvars and opens the PR. A
#       person still merges it; nothing here deploys.
# Why EventBridge, not polling: the PR appears within about a minute of the
#       approval, and nothing runs (or costs) the rest of the time.
# The token: GitHub can't be called with AWS credentials, so the connection
#       holds a fine-grained GitHub token (this repo only; Contents + Pull
#       requests). Terraform creates the connection with a PLACEHOLDER and
#       ignores later changes to it; you put the real token in once by hand
#       (aws events update-connection), so the token never enters Terraform
#       state or the repo. EventBridge keeps it in Secrets Manager.
# Re-sends: the event fires on any change to a package that is Approved (an
#       edited description, say). The workflow copes: an already-deployed
#       version means no PR, and an existing promote/v<N> branch fails clearly.
# The champion (6h): after a deploy, `promotion verify --record-champion`
#       writes the version really serving to the SSM parameter below. The
#       training pipeline compares challengers with THAT model, not just the
#       newest Approved one (approved is not the same as in production).
#       Terraform creates it as "unset" and ignores its value from then on.
# Cost: the connection's Secrets Manager secret, ~$0.40 a month; the rule,
#       API calls and the parameter are effectively free. PERSISTENT:
#       approvals can happen on days the stack is down.
# DR instance (Phase 7): the champion parameter exists in every region (the DR
#       deploy records what it serves), but the approval -> PR rule only runs
#       in the primary region (count = 0 elsewhere): during a disaster a model
#       is promoted by hand. Adding count moved the primary region's objects
#       to [0] automatically - its plan shows "moved", not destroy/create.
# -----------------------------------------------------------------------------
locals {
  github_dispatch_url = "https://api.github.com/repos/${var.github_repository}/dispatches"
  promotion_count     = local.is_primary ? 1 : 0
}

resource "aws_ssm_parameter" "champion" {
  #checkov:skip=CKV2_AWS_34:Holds a model package ARN, not a secret - a SecureString would only add a KMS dependency
  name        = "/${local.name}/model/champion"
  description = "Model package ARN the deploy last verified as serving: the champion challengers are compared with"
  type        = "String"
  value       = "unset" # the deploy writes the real value

  lifecycle {
    ignore_changes = [value] # written by the deploy workflow, not by Terraform
  }
}

resource "aws_cloudwatch_event_connection" "github" {
  count = local.promotion_count

  name               = "${local.name}-github"
  description        = "GitHub API token for repository_dispatch (promotion PRs). Set by hand; see promotion.tf."
  authorization_type = "API_KEY"

  auth_parameters {
    api_key {
      key   = "Authorization"
      value = "Bearer set-by-hand" # placeholder; the real token is never in Terraform
    }
  }

  lifecycle {
    ignore_changes = [auth_parameters] # the token is set (and rotated) outside Terraform
  }
}

resource "aws_cloudwatch_event_api_destination" "github_dispatch" {
  count = local.promotion_count

  name                             = "${local.name}-github-dispatch"
  description                      = "GitHub repository_dispatch for ${var.github_repository}"
  invocation_endpoint              = local.github_dispatch_url
  http_method                      = "POST"
  invocation_rate_limit_per_second = 1
  connection_arn                   = aws_cloudwatch_event_connection.github[0].arn
}

resource "aws_cloudwatch_event_rule" "model_approved" {
  count = local.promotion_count

  name        = "${local.name}-model-approved"
  description = "A fs-fraud-detection version became Approved: open its promotion PR"

  event_pattern = jsonencode({
    source        = ["aws.sagemaker"]
    "detail-type" = ["SageMaker Model Package State Change"]

    detail = {
      ModelPackageGroupName = [aws_sagemaker_model_package_group.fraud.model_package_group_name]
      ModelApprovalStatus   = ["Approved"]
    }
  })
}

resource "aws_cloudwatch_event_target" "model_approved" {
  count = local.promotion_count

  rule      = aws_cloudwatch_event_rule.model_approved[0].name
  target_id = "github-repository-dispatch"
  arn       = aws_cloudwatch_event_api_destination.github_dispatch[0].arn
  role_arn  = aws_iam_role.promotion_events[0].arn

  http_target {
    header_parameters = {
      Accept                 = "application/vnd.github+json"
      "X-GitHub-Api-Version" = "2022-11-28"
    }
  }

  # The SageMaker event in, GitHub's repository_dispatch body out.
  input_transformer {
    input_paths = {
      version = "$.detail.ModelPackageVersion"
    }
    input_template = <<-EOT
      {"event_type": "model-approved", "client_payload": {"version": "<version>"}}
    EOT
  }

  retry_policy {
    maximum_event_age_in_seconds = 3600 # GitHub briefly down: keep trying for an hour
    maximum_retry_attempts       = 10
  }
}

# --- the role EventBridge uses to call the API destination ------------------------
data "aws_iam_policy_document" "events_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.aws_account_id]
    }
  }
}

resource "aws_iam_role" "promotion_events" {
  count = local.promotion_count

  name               = "${local.name}-promotion-events${local.suffix}"
  description        = "EventBridge: call the GitHub repository_dispatch API destination when a model is approved"
  assume_role_policy = data.aws_iam_policy_document.events_assume.json
}

data "aws_iam_policy_document" "promotion_events" {
  count = local.promotion_count

  statement {
    sid     = "InvokeGitHubDispatch"
    actions = ["events:InvokeApiDestination"]
    resources = [
      aws_cloudwatch_event_api_destination.github_dispatch[0].arn,
      # the ARN can carry a generated suffix (api-destination/<name>/<id>)
      "arn:aws:events:${var.aws_region}:${var.aws_account_id}:api-destination/${aws_cloudwatch_event_api_destination.github_dispatch[0].name}/*",
    ]
  }
}

resource "aws_iam_role_policy" "promotion_events" {
  count = local.promotion_count

  name   = "invoke-github-dispatch"
  role   = aws_iam_role.promotion_events[0].id
  policy = data.aws_iam_policy_document.promotion_events[0].json
}
