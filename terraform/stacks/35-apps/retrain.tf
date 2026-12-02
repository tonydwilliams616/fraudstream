# -----------------------------------------------------------------------------
# 35-apps/retrain.tf - from the drift alarm to a retrain (Phase 6f).
#
# What:
#   1. REQUEST: when fs-data-drift goes into ALARM, an EventBridge rule puts the
#      alarm's state-change event on an SQS queue (fs-retrain-requests). That
#      message is the retrain request: "drift was seen at time X".
#   2. CHECK: every 15 minutes, EventBridge Scheduler starts a Fargate task
#      running `python -m fraudstream.retrain check` (pipeline image). With no
#      request it exits at once. With one, it works out whether enough days
#      AFTER the drift have matured (chargebacks take up to 3 simulated days);
#      when they have, it builds live/vN, starts the training pipeline on the
#      post-drift days only, and deletes the request - one retrain per drift.
#      The gate still decides; a person still approves (6g).
# Why wait: detecting drift needs no labels, retraining does. Retraining as
#      soon as the alarm rings would learn mostly from the OLD world, because
#      the new world's labels haven't arrived yet.
# Why a queue: it remembers the request between runs, so the job keeps no
#      state of its own, and a message that isn't deleted is simply seen again.
#      No Lambda needed: EventBridge writes to SQS directly.
# Roles: from 19-ml (roles-retrain.tf): the job's own role (this queue, read
#      the archive and labels, write live/*, start this one pipeline) and the
#      scheduler role shared with the drift check.
# Cost: SQS and the rule - effectively $0. The task is 1 vCPU / 4 GB x86 for
#      well under a minute when there's nothing to do (~$0.005 an hour), and a
#      few minutes when it builds a dataset. The retrain itself is the
#      pipeline's usual ~$0.10. Ephemeral: destroyed with 35-apps every night,
#      so an open request never survives into the next session.
# -----------------------------------------------------------------------------
resource "aws_sqs_queue" "retrain_requests" {
  name                       = local.ml.retrain_check.queue_name
  message_retention_seconds  = 86400 # a request older than a day belongs to a session that's gone
  visibility_timeout_seconds = 900   # the check keeps a request hidden while it works on it
  sqs_managed_sse_enabled    = true
}

data "aws_iam_policy_document" "retrain_requests" {
  statement {
    sid       = "DriftAlarmToQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.retrain_requests.arn]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.drift_alarm.arn]
    }
  }
}

resource "aws_sqs_queue_policy" "retrain_requests" {
  queue_url = aws_sqs_queue.retrain_requests.id
  policy    = data.aws_iam_policy_document.retrain_requests.json
}

resource "aws_cloudwatch_event_rule" "drift_alarm" {
  name        = "${var.project_name}-drift-alarm-to-retrain"
  description = "fs-data-drift went into ALARM: file a retrain request"

  event_pattern = jsonencode({
    source        = ["aws.cloudwatch"]
    "detail-type" = ["CloudWatch Alarm State Change"]
    resources     = [aws_cloudwatch_metric_alarm.data_drift.arn]

    detail = {
      state = { value = ["ALARM"] }
    }
  })
}

resource "aws_cloudwatch_event_target" "drift_alarm" {
  rule      = aws_cloudwatch_event_rule.drift_alarm.name
  target_id = "retrain-requests"
  arn       = aws_sqs_queue.retrain_requests.arn
}

resource "aws_cloudwatch_log_group" "retrain_check" {
  #checkov:skip=CKV_AWS_158:CloudWatch Logs encrypts at rest by default; a customer-managed KMS key adds cost for no benefit on synthetic data
  #checkov:skip=CKV_AWS_338:Job logs are for troubleshooting a session; 7 days is enough
  name              = "/${var.project_name}/apps/retrain-check"
  retention_in_days = var.log_retention_days
}

resource "aws_ecs_task_definition" "retrain_check" {
  #checkov:skip=CKV_AWS_249:Two different roles from 19-ml (task execution vs the job's own role); checkov can't resolve remote state, so it sees two unknowns as equal
  family                   = local.ml.retrain_check.family
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 4096 # a whole session plus the reference tables, in pandas
  execution_role_arn       = local.ml.ecs_task_execution_role_arn
  task_role_arn            = local.ml.retrain_check.task_role_arn

  runtime_platform {
    cpu_architecture        = "X86_64" # the pipeline image is built for x86
    operating_system_family = "LINUX"
  }

  volume {
    name = "tmp"
  }

  container_definitions = jsonencode([
    {
      name                   = "retrain-check"
      image                  = "${data.aws_ecr_repository.pipeline.repository_url}@${data.aws_ecr_image.pipeline.image_digest}"
      essential              = true
      user                   = "10001"
      readonlyRootFilesystem = true
      entryPoint             = ["python", "-m", "fraudstream.retrain"]
      command                = ["check"]

      mountPoints = [
        { sourceVolume = "tmp", containerPath = "/tmp", readOnly = false }
      ]

      environment = [
        { name = "RETRAIN_QUEUE_URL", value = aws_sqs_queue.retrain_requests.url },
        { name = "SCORED_BUCKET", value = local.buckets["scored"] },
        { name = "DATASETS_BUCKET", value = local.buckets["datasets"] },
        { name = "REFERENCE_DATASET", value = local.dataset_uri },
        { name = "TRAIN_DAYS", value = tostring(var.retrain_train_days) },
        { name = "VALID_DAYS", value = tostring(var.retrain_valid_days) },
        { name = "AWS_DEFAULT_REGION", value = var.aws_region },
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.retrain_check.name
          awslogs-region        = var.aws_region
          awslogs-stream-prefix = "retrain-check"
        }
      }
    }
  ])
}

resource "aws_scheduler_schedule" "retrain_check" {
  #checkov:skip=CKV_AWS_297:The schedule holds only a task ARN and network settings - nothing sensitive to encrypt with a customer-managed key
  name                         = "${var.project_name}-retrain-check"
  description                  = "Retrain check: start a retrain once enough post-drift days have matured"
  schedule_expression          = var.retrain_check_schedule
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = local.streaming.ecs_cluster_arn
    role_arn = local.ml.retrain_check.scheduler_role_arn

    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.retrain_check.arn
      launch_type         = "FARGATE"
      task_count          = 1

      network_configuration {
        subnets          = local.net.app_subnet_ids
        security_groups  = [local.net.security_group_ids["apps"]]
        assign_public_ip = false
      }
    }

    retry_policy {
      maximum_retry_attempts = 2
    }
  }
}
