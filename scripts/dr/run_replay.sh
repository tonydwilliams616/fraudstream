#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# scripts/dr/run_replay.sh - start the archive replay as a one-off ECS task (Phase 7).
#
# What: runs the simulator's task definition once, in the app subnets of the
#       chosen region, with two overrides:
#         - task role: fs-replay[-<region>] (reads the archive; the simulator's
#           own role can't)
#         - command: `replay --from ... --to ... --bucket ... --rate ...`, which
#           the image's entry point (python -m fraudstream.simulator) hands to
#           fraudstream.simulator.replay
#       Everything it needs (cluster, task definition, subnets, security group,
#       role) is read from the stacks' outputs in that region via tf-region.sh.
# Why:  MSK only accepts connections from inside the VPC, so the replay can't
#       run on a laptop. The simulator image already has the Kafka client and
#       MSK IAM authentication.
#
# Usage: scripts/dr/run_replay.sh REGION FROM_HOUR TO_HOUR [RATE]
#   scripts/dr/run_replay.sh us-west-2 2026-12-16T14 2026-12-16T15
#   FROM/TO are scoring hours in UTC (archive folders); TO is exclusive.
#   RATE: messages per second, default 100.
# Watch: the simulator's log group (/fs/apps/simulator), the stream with this task's ID.
# Needs: the stacks up in REGION (30-streaming, 35-apps) and AWS credentials
#        for the fraudstream account (source ./aws-login.sh).
# -----------------------------------------------------------------------------
set -euo pipefail

ACCOUNT_ID="831547420318"
PRIMARY_REGION="us-east-1"

if [[ $# -lt 3 ]]; then
  echo "usage: $0 REGION FROM_HOUR TO_HOUR [RATE]   (hours as YYYY-MM-DDTHH, UTC)" >&2
  exit 2
fi
region="$1" from="$2" to="$3" rate="${4:-100}"

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tf_out() { "$here/../tf-region.sh" "$region" "$1" output "${@:2}" 2>/dev/null; }

cluster=$(tf_out 30-streaming -raw ecs_cluster_name)
task_def=$(tf_out 35-apps -raw simulator_task_definition_arn)
subnets=$(tf_out 10-network -json app_subnet_ids | jq -r 'join(",")')
security_group=$(tf_out 10-network -json security_group_ids | jq -r '.apps')
role=$(tf_out 19-ml -raw replay_role_arn)
for name in cluster task_def subnets security_group role; do
  if [[ -z "${!name}" ]]; then
    echo "error: couldn't read $name from the stacks in $region - are 30-streaming and 35-apps up?" >&2
    exit 1
  fi
done

# The scored archive in this region: the original in the primary region, the
# replica (fs-scored-<account>-<region>) anywhere else.
bucket="fs-scored-${ACCOUNT_ID}"
if [[ "$region" != "$PRIMARY_REGION" ]]; then
  bucket="${bucket}-${region}"
fi

overrides=$(jq -n --arg role "$role" --arg from "$from" --arg to "$to" \
  --arg bucket "$bucket" --arg rate "$rate" '{
    taskRoleArn: $role,
    containerOverrides: [{
      name: "simulator",
      command: ["replay", "--from", $from, "--to", $to, "--bucket", $bucket, "--rate", $rate]
    }]
  }')

echo "Replaying s3://${bucket} scoring hours ${from} .. ${to} (exclusive) at ${rate}/s in ${region}" >&2
aws ecs run-task \
  --region "$region" \
  --cluster "$cluster" \
  --task-definition "$task_def" \
  --launch-type FARGATE \
  --started-by fs-replay \
  --network-configuration "awsvpcConfiguration={subnets=[${subnets}],securityGroups=[${security_group}],assignPublicIp=DISABLED}" \
  --overrides "$overrides" \
  --query 'tasks[0].taskArn' --output text
