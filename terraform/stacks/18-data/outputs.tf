# -----------------------------------------------------------------------------
# 18-data/outputs.tf - bucket names and ARNs, read by later stacks (19-ml roles,
# 35-apps consumer, 40-serving data capture) via terraform_remote_state, and by
# the dataset script in session 2.
# -----------------------------------------------------------------------------
output "bucket_names" {
  description = "Bucket names by short name (datasets, artefacts, scored, capture)."
  value       = { for k, b in module.bucket : k => b.id }
}

output "bucket_arns" {
  description = "Bucket ARNs by short name - for IAM policies in later stacks."
  value       = { for k, b in module.bucket : k => b.arn }
}

output "replica_bucket_names" {
  description = "DR-region replica bucket names by short name (datasets, artefacts, scored)."
  value       = { for k, b in module.replica : k => b.id }
}

output "replica_bucket_arns" {
  description = "DR-region replica bucket ARNs by short name - for DR stacks' IAM policies."
  value       = { for k, b in module.replica : k => b.arn }
}

output "replication_role_arn" {
  description = "Role S3 assumes to copy new objects to the DR region."
  value       = aws_iam_role.replication.arn
}

output "batch_replication_role_arn" {
  description = "Role for the one-off Batch Replication backfill (scripts/ops/backfill_replication.sh)."
  value       = aws_iam_role.batch_replication.arn
}
