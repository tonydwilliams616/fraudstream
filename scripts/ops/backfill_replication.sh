#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# scripts/ops/backfill_replication.sh - copy objects that existed BEFORE
# cross-region replication was switched on to the DR region (Phase 7).
#
# What: one S3 Batch Replication job per replicated bucket (datasets,
#       artefacts, scored). Each job builds its own object list from the
#       bucket's replication rule, keeps only objects whose replication status
#       is NONE or FAILED, and pushes them through the same rule, so they land
#       in the us-west-2 replica as if they had just been written. A completion
#       report (one CSV line per object) goes to
#       s3://fs-artefacts-<account>/dr/batch-replication/<bucket>/.
# Why:  replication rules only copy new writes. Without this, the DR region
#       would have no copy of the current model's artefacts or the datasets.
#       Safe to re-run: objects already copied are skipped by the filter.
#
# Usage:
#   scripts/ops/backfill_replication.sh start          create the three jobs
#   scripts/ops/backfill_replication.sh status ID...   show each job's progress
#   scripts/ops/backfill_replication.sh verify         compare object counts
#
# Why verify: a job that reports "Complete, 0 failed" only covered the objects
# it considered ELIGIBLE. The first run silently left out every SSE-KMS
# object (all SageMaker outputs) because the rule didn't include them yet.
# Counting both sides is the real check. The replica may hold MORE objects:
# deletes are not replicated.
#
# Needs: AWS credentials for the fraudstream account (source ./aws-login.sh).
# Cost: ~$0.25 per job + $1 per million objects + $0.02/GB copied.
# -----------------------------------------------------------------------------
set -euo pipefail

ACCOUNT_ID="831547420318"
REGION="us-east-1"
DR_REGION="us-west-2"
BUCKETS=(datasets artefacts scored)
ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/fs-s3-batch-replication"
REPORT_BUCKET_ARN="arn:aws:s3:::fs-artefacts-${ACCOUNT_ID}"
REPORT_PREFIX="dr/batch-replication"

usage() {
  echo "usage: $0 start | status JOB_ID [JOB_ID...] | verify" >&2
  exit 2
}

# Refuse to run against any other account, whatever credentials are active
check_account() {
  local actual
  actual=$(aws sts get-caller-identity --query Account --output text)
  if [[ "$actual" != "$ACCOUNT_ID" ]]; then
    echo "error: credentials are for account $actual, expected $ACCOUNT_ID" >&2
    exit 1
  fi
}

start_jobs() {
  local bucket source_arn token job_id
  for bucket in "${BUCKETS[@]}"; do
    source_arn="arn:aws:s3:::fs-${bucket}-${ACCOUNT_ID}"
    # Same token within the same minute = same job, so an immediate retry
    # after a network error can't create a duplicate, but a deliberate re-run
    # later (e.g. after a rule change) starts a new job
    token="fs-backfill-${bucket}-$(date -u +%Y%m%dT%H%M)"

    job_id=$(aws s3control create-job \
      --region "$REGION" \
      --account-id "$ACCOUNT_ID" \
      --operation '{"S3ReplicateObject":{}}' \
      --manifest-generator "{\"S3JobManifestGenerator\":{
          \"ExpectedBucketOwner\":\"${ACCOUNT_ID}\",
          \"SourceBucket\":\"${source_arn}\",
          \"EnableManifestOutput\":false,
          \"Filter\":{\"EligibleForReplication\":true,
                      \"ObjectReplicationStatuses\":[\"NONE\",\"FAILED\"]}}}" \
      --report "{\"Bucket\":\"${REPORT_BUCKET_ARN}\",
          \"Prefix\":\"${REPORT_PREFIX}/fs-${bucket}\",
          \"Format\":\"Report_CSV_20180820\",
          \"Enabled\":true,
          \"ReportScope\":\"AllTasks\"}" \
      --priority 10 \
      --role-arn "$ROLE_ARN" \
      --no-confirmation-required \
      --client-request-token "$token" \
      --description "Backfill fs-${bucket} to the DR region" \
      --query JobId --output text)

    echo "fs-${bucket}: job ${job_id}"
  done
  echo
  echo "Check progress with: $0 status <job ids above>"
}

show_status() {
  local job_id
  for job_id in "$@"; do
    aws s3control describe-job \
      --region "$REGION" \
      --account-id "$ACCOUNT_ID" \
      --job-id "$job_id" \
      --query 'Job.[Description,Status,ProgressSummary.TotalNumberOfTasks,ProgressSummary.NumberOfTasksSucceeded,ProgressSummary.NumberOfTasksFailed]' \
      --output text
  done
}

count_objects() {
  aws s3 ls "s3://$1/" --recursive --summarize --region "$2" |
    awk '/Total Objects:/ {print $3}'
}

verify_counts() {
  local bucket source replica src_count dst_count verdict
  printf '%-14s %8s %8s  %s\n' bucket source replica verdict
  for bucket in "${BUCKETS[@]}"; do
    source="fs-${bucket}-${ACCOUNT_ID}"
    replica="${source}-${DR_REGION}"
    src_count=$(count_objects "$source" "$REGION")
    dst_count=$(count_objects "$replica" "$DR_REGION")
    if ((dst_count >= src_count)); then verdict="OK"; else verdict="MISSING $((src_count - dst_count))"; fi
    printf '%-14s %8s %8s  %s\n' "$bucket" "$src_count" "$dst_count" "$verdict"
  done
}

[[ $# -ge 1 ]] || usage
check_account

case "$1" in
  start)
    start_jobs
    ;;
  verify)
    verify_counts
    ;;
  status)
    shift
    [[ $# -ge 1 ]] || usage
    show_status "$@"
    ;;
  *)
    usage
    ;;
esac
