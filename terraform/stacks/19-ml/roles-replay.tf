# -----------------------------------------------------------------------------
# 19-ml/roles-replay.tf - the task role for the DR replay (Phase 7).
#
# What: fs-replay (fs-replay-<region> outside the primary region). It may
#       connect to MSK and produce to the transactions topic, and READ the
#       scored archive (scored/*) - nothing else.
# Why a separate role: the replay runs the simulator's image and task
#       definition as a one-off task (scripts/dr/run_replay.sh overrides the
#       task role). The simulator's own role is deliberately write-only on S3
#       - it can't read the archive - and stays that way.
# Stack type: PERSISTENT (IAM, free). Used only during a DR drill.
# -----------------------------------------------------------------------------
resource "aws_iam_role" "replay" {
  name               = "${local.name}-replay${local.suffix}"
  description        = "DR replay: read the scored archive and produce it to the transactions topic"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

data "aws_iam_policy_document" "replay" {
  statement {
    sid       = "KafkaConnect"
    actions   = ["kafka-cluster:Connect", "kafka-cluster:WriteDataIdempotently"]
    resources = [local.kafka_cluster]
  }

  statement {
    sid = "KafkaProduceTransactions"
    actions = [
      "kafka-cluster:CreateTopic",
      "kafka-cluster:DescribeTopic",
      "kafka-cluster:WriteData",
    ]
    resources = [local.kafka_topic["transactions"]]
  }

  # List only the archive's own folders
  statement {
    sid       = "ListArchive"
    actions   = ["s3:ListBucket"]
    resources = [local.buckets["scored"]]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["scored/*"]
    }
  }

  statement {
    sid       = "ReadArchive"
    actions   = ["s3:GetObject"]
    resources = ["${local.buckets["scored"]}/scored/*"]
  }
}

resource "aws_iam_role_policy" "replay" {
  name   = "replay"
  role   = aws_iam_role.replay.id
  policy = data.aws_iam_policy_document.replay.json
}
