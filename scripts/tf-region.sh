#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# scripts/tf-region.sh - run Terraform for one stack in one region (Phase 7).
#
# What: the same stack code runs as one instance per region. This wrapper
#       points an instance at the right state and the right region:
#         - state: us-east-1 uses the backend in versions.tf; any other region
#           overrides it at init (-backend-config) with that region's own
#           state bucket, fs-tfstate-<account>-<region>
#         - TF_VAR_aws_region: the stack picks its per-region settings (VPC
#           range, AZs, image accounts) and names from this
#         - TF_DATA_DIR=.terraform-<region>: a separate init folder per region,
#           so a later command can never use the other region's state by mistake
# Why:  a DR instance must never read or write state in the region it is
#       recovering from, and a laptop must never confuse the two instances.
#
# Usage: scripts/tf-region.sh REGION STACK TERRAFORM_ARGS...
#   scripts/tf-region.sh us-west-2 10-network plan
#   scripts/tf-region.sh us-west-2 10-network apply
#   scripts/tf-region.sh us-east-1 19-ml plan
#
# Needs: AWS credentials for the fraudstream account (source ./aws-login.sh).
# -----------------------------------------------------------------------------
set -euo pipefail

ACCOUNT_ID="831547420318"
PRIMARY_REGION="us-east-1"
ALLOWED_REGIONS=(us-east-1 us-west-2)

usage() {
  echo "usage: $0 REGION STACK TERRAFORM_ARGS..." >&2
  echo "  REGION: ${ALLOWED_REGIONS[*]}" >&2
  exit 2
}

[[ $# -ge 3 ]] || usage
region="$1"
stack="$2"
shift 2

if [[ ! " ${ALLOWED_REGIONS[*]} " == *" ${region} "* ]]; then
  echo "error: region '${region}' is not one of: ${ALLOWED_REGIONS[*]}" >&2
  exit 2
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
stack_dir="${repo_root}/terraform/stacks/${stack}"
if [[ ! -d "$stack_dir" ]]; then
  echo "error: no stack at terraform/stacks/${stack}" >&2
  exit 2
fi

cd "$stack_dir"
export TF_VAR_aws_region="$region"
export TF_DATA_DIR=".terraform-${region}"

init_args=(-input=false)
if [[ "$region" != "$PRIMARY_REGION" ]]; then
  init_args+=(
    -backend-config="bucket=fs-tfstate-${ACCOUNT_ID}-${region}"
    -backend-config="region=${region}"
  )
fi

echo ">> ${stack} in ${region} (state: ${TF_DATA_DIR})" >&2
terraform init "${init_args[@]}" >/dev/null
terraform "$@"
