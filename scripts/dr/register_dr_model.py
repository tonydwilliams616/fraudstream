"""scripts/dr/register_dr_model.py - registers the last known-good model in the DR region's registry.

What: reads a pipeline run's metrics.json and model.tar.gz from the REPLICATED
      artefacts bucket in us-west-2 (fs-artefacts-<account>-us-west-2) and
      registers them in the us-west-2 fs-fraud-detection group, with the
      us-west-2 copy of SageMaker's built-in XGBoost container. Registering the
      same run twice does nothing and prints the existing version.
Why:  a model package belongs to one region's registry, and the container image
      and S3 locations it names must be in that region too. In a disaster the
      us-east-1 registry is unreachable, so this uses ONLY what was replicated:
      the run's files. Nothing here calls us-east-1.
Approval: --approve registers the version as Approved. That is a person's
      decision in the runbook (docs/DR.md): the run was already approved and
      served in us-east-1, and DR restores the last known-good model, not a new
      candidate. The version records where it came from (restored_from).
Then: pin the printed ARN in terraform/stacks/40-serving/us-west-2.tfvars (PR)
      and deploy 40-serving in us-west-2 (scripts/tf-region.sh).

Usage (repo root, venv active, `source ./aws-login.sh` first):
  python scripts/dr/register_dr_model.py 3of8k0a200sb --approve --source "us-east-1 fs-fraud-detection/9"
"""

from __future__ import annotations

import argparse
import json
import sys

import boto3

from fraudstream.registry import package_request, register

ACCOUNT_ID = "831547420318"
DR_REGION = "us-west-2"
DEFAULT_GROUP = "fs-fraud-detection"
PIPELINE_PREFIX = "models/fraud-pipeline/runs"


def find_model_key(s3, bucket: str, run_id: str) -> str:
    """Key of the run's model.tar.gz (the training job's name is in the path)."""
    prefix = f"{PIPELINE_PREFIX}/{run_id}/model/"
    keys = [
        obj["Key"]
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        for obj in page.get("Contents", [])
        if obj["Key"].endswith("/output/model.tar.gz")
    ]
    if len(keys) != 1:
        raise SystemExit(
            f"expected one model.tar.gz under s3://{bucket}/{prefix}, found {len(keys)}"
        )
    return keys[0]


def main(argv: list[str] | None = None, s3=None, sagemaker=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("run_id", help="pipeline run of the last known-good model, e.g. 3of8k0a200sb")
    p.add_argument("--approve", action="store_true", help="register as Approved (runbook decision)")
    p.add_argument(
        "--source", default="", help='where it was served, e.g. "us-east-1 fs-fraud-detection/9"'
    )
    p.add_argument("--bucket", default=f"fs-artefacts-{ACCOUNT_ID}-{DR_REGION}")
    p.add_argument("--group", default=DEFAULT_GROUP)
    args = p.parse_args(argv)

    s3 = s3 or boto3.client("s3", region_name=DR_REGION)
    sagemaker = sagemaker or boto3.client("sagemaker", region_name=DR_REGION)

    metrics_key = f"{PIPELINE_PREFIX}/{args.run_id}/evaluation/metrics.json"
    metrics = json.loads(s3.get_object(Bucket=args.bucket, Key=metrics_key)["Body"].read())
    model_key = find_model_key(s3, args.bucket, args.run_id)

    request = package_request(
        metrics,
        model_data_url=f"s3://{args.bucket}/{model_key}",
        metrics_url=f"s3://{args.bucket}/{metrics_key}",
        group=args.group,
        region=DR_REGION,
        approval="Approved" if args.approve else "PendingManualApproval",
    )
    request["ModelPackageDescription"] = ("DR copy. " + request["ModelPackageDescription"])[:1024]
    if args.source:
        request["CustomerMetadataProperties"]["restored_from"] = args.source

    arn, created = register(sagemaker, request)
    status = sagemaker.describe_model_package(ModelPackageName=arn)["ModelApprovalStatus"]
    print(("Registered " if created else "Already registered: ") + arn)
    print(f"Status: {status}")
    print(f'Pin it in terraform/stacks/40-serving/{DR_REGION}.tfvars:  model_package_arn = "{arn}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
