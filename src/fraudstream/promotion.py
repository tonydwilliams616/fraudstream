"""fraudstream.promotion - promote an Approved model to the endpoint, and check one is.

What:
  python -m fraudstream.promotion promote --version 2
      checks fs-fraud-detection/2 is Approved, then rewrites
      terraform/stacks/40-serving/model.auto.tfvars to serve it (with a comment
      saying what it is and why it can be trusted) and keeps the version it
      replaces as previous_model_package_arn - the last-known-good that a canary
      rollback returns to. The promotion IS the PR that commits it: the
      "Promote model" workflow (promote-model.yml) runs this, then opens that
      PR, when a version is approved; you can also run it by hand.
  python -m fraudstream.promotion pr-body --version 9
      checks the version is Approved and prints the promotion PR's description:
      what it replaces, the run, commit and dataset it came from, and the
      evaluation gate's evidence (challenger vs champion on the same days, read
      from the run's evaluation.json). The "Promote model" workflow uses it, so
      the PR carries the evidence for the reviewer. Changes no files.
  python -m fraudstream.promotion check
      reads the version in model.auto.tfvars and exits 1 unless it is Approved.
      The deploy workflow runs this on the PR's plan and again right before it
      applies 40-serving.
  python -m fraudstream.promotion verify
      AFTER 40-serving is applied: follows the live endpoint to the model package
      it is really serving and exits 1 unless that is the one in model.auto.tfvars.
      Needed because a blue/green update that SageMaker abandons or rolls back
      can still be reported by Terraform as "Modifications complete" - the
      deploy then looks green while the old model keeps serving.
      --record-champion /fs/model/champion: once verified, records that version
      in SSM. The training pipeline reads it, so challengers are compared with
      the model actually in production, not just the newest Approved one.
Why: the registry's approval and git's record of what's deployed are two separate
     facts. This keeps them in step: nothing reaches the endpoint unless a person
     approved it in the registry AND a reviewed commit put it in the file.
     Three layers refuse an unapproved model: the PR check, the check before
     apply, and the consumer at runtime.
Light on purpose: only the standard library plus boto3 (imported when needed),
     so the workflows can run it without installing the training libraries.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

GROUP = "fs-fraud-detection"
TFVARS = Path("terraform/stacks/40-serving/model.auto.tfvars")
_ARN_LINE = re.compile(r'^model_package_arn\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
_PREVIOUS_LINE = re.compile(r'^previous_model_package_arn\s*=\s*"([^"]*)"\s*$', re.MULTILINE)
_ARN = re.compile(
    r"^arn:aws:sagemaker:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):"
    r"model-package/(?P<group>[\w-]+)/(?P<version>\d+)$"
)


class NotApproved(Exception):
    """The model package may not be deployed."""


EVALUATION_KEY = "models/fraud-pipeline/runs/{run_id}/evaluation/evaluation.json"


class NotServing(Exception):
    """The endpoint is not serving the model package git says it should."""


# --- the tfvars file ----------------------------------------------------------------
def read_arn(text: str) -> str:
    """The model_package_arn in model.auto.tfvars (exactly one)."""
    found = _ARN_LINE.findall(text)
    if len(found) != 1:
        raise ValueError(f"expected one model_package_arn line, found {len(found)}")
    return found[0]


def read_previous(text: str) -> str:
    """The last-known-good ARN kept for rollbacks ("" if there is none)."""
    found = _PREVIOUS_LINE.findall(text)
    if len(found) > 1:
        raise ValueError(
            f"expected at most one previous_model_package_arn line, found {len(found)}"
        )
    return found[0] if found else ""


def parse_arn(arn: str) -> dict:
    match = _ARN.match(arn)
    if not match:
        raise ValueError(f"not a versioned model package ARN: {arn}")
    return {**match.groupdict(), "version": int(match["version"])}


def with_version(arn: str, version: int) -> str:
    """The same group's ARN with another version number."""
    p = parse_arn(arn)
    return f"arn:aws:sagemaker:{p['region']}:{p['account']}:model-package/{p['group']}/{version}"


def render(package: dict, previous_arn: str = "") -> str:
    """model.auto.tfvars serving a described package, keeping previous_arn ready."""
    props = package.get("CustomerMetadataProperties", {})
    approved = package.get("LastModifiedTime") or package.get("CreationTime")
    version = package["ModelPackageVersion"]
    description = package.get("ModelPackageDescription", "")
    run = props.get("run_id", "?")
    commit = props.get("git_commit", "?")[:12]
    dataset = props.get("dataset", "?")
    xgboost = props.get("xgboost_version", "?")
    status = package["ModelApprovalStatus"]
    if hasattr(approved, "strftime"):
        status += f" ({approved:%d %b %Y})"
    if package.get("ApprovalDescription"):
        status += f": {package['ApprovalDescription']}"
    details = [
        f"# Version {version}: {description}",
        f"# Run {run}, commit {commit}, dataset {dataset}, XGBoost {xgboost}.",
        f"# Status {status}",
    ]
    return "\n".join(
        [
            "# " + "-" * 77,
            "# 40-serving/model.auto.tfvars - THE model in production.",
            "#",
            "# Promoting a model = a PR that changes this file, made with",
            "#   python -m fraudstream.promotion promote --version <N>",
            "# which refuses any version that isn't Approved in the registry. The PR's",
            "# plan shows exactly what changes; merging + approving the deploy rolls it",
            "# out (blue/green). Rolling back = reverting the commit. The nightly rebuild",
            "# always restores this version.",
            "# previous_model_package_arn is the last-known-good version: it stays",
            "# deployed (model + endpoint config, no instances) so that a canary which",
            "# rolls back has a config to return to. promote moves the served version",
            "# here; the one before that is deleted.",
            "#",
            *details,
            "# " + "-" * 77,
            f'model_package_arn          = "{package["ModelPackageArn"]}"',
            f'previous_model_package_arn = "{previous_arn}"',
            "",
        ]
    )


# --- the promotion PR's description ----------------------------------------------------
def evaluation_location(package: dict) -> tuple[str, str]:
    """(bucket, key) of the evaluation.json written by the run that made this package."""
    run_id = package.get("CustomerMetadataProperties", {}).get("run_id")
    if not run_id:
        raise ValueError(f"{package['ModelPackageArn']} has no run_id - not made by the pipeline")
    account = parse_arn(package["ModelPackageArn"])["account"]
    return f"fs-artefacts-{account}", EVALUATION_KEY.format(run_id=run_id)


def _metric(part: dict, name: str, digits: int = 4) -> str:
    value = (part or {}).get(name)
    return "n/a" if value is None else f"{value:.{digits}f}"


def render_pr_body(package: dict, evaluation: dict, current_arn: str) -> str:
    """Markdown for the promotion PR: what changes, and the gate's evidence."""
    props = package.get("CustomerMetadataProperties", {})
    version = package["ModelPackageVersion"]
    current = parse_arn(current_arn)["version"]
    challenger = evaluation.get("challenger", {})
    champion = evaluation.get("champion") or {}
    champion_name = f"Champion (v{champion['version']})" if champion.get("version") else "Champion"
    gate = evaluation.get("gate", {})
    rows = [
        ("PR-AUC", "pr_auc", 4),
        ("Recall at the alert threshold", "recall", 4),
        ("Precision at the alert threshold", "precision", 4),
        ("Alerts per day", "alerts_per_day", 1),
        ("Alert threshold", "threshold", 4),
    ]
    lines = [
        f"Promotes **{GROUP} v{version}** to the endpoint, replacing v{current}.",
        "",
        f"- Registry status: **{package['ModelApprovalStatus']}**"
        + (f": {package['ApprovalDescription']}" if package.get("ApprovalDescription") else ""),
        (
            f"- Pipeline run `{props.get('run_id', '?')}`,"
            f" commit `{props.get('git_commit', '?')[:12]}`,"
            f" dataset `{props.get('dataset', '?')}`"
        ),
        "",
        "### Evaluation gate: both models on the same validation and test days",
        "",
        f"| | Challenger (v{version}) | {champion_name} |",
        "|---|---|---|",
        *(
            f"| {label} | {_metric(challenger, key, d)} | {_metric(champion, key, d)} |"
            for label, key, d in rows
        ),
        "",
        f"Gate: **{'passed' if gate.get('passed') else 'NOT passed'}**",
        "",
        "| Check | Value | Required | Passed |",
        "|---|---|---|---|",
        *(
            f"| {c['check']} | {c['value']} | {c['required']} | {'yes' if c['passed'] else 'no'} |"
            for c in gate.get("checks", [])
        ),
        "",
        "### What merging does",
        "",
        (
            f"- The deploy applies 40-serving: v{version} rolls out as a canary, and"
            f" v{current} is kept as last-known-good for an automatic rollback."
        ),
        "- Merge only while the stack is up; otherwise leave this PR open.",
        "- Rolling back later: revert this commit.",
        "",
        "Opened by the Promote model workflow after the version was approved in the registry.",
    ]
    return "\n".join(lines) + "\n"


def pr_body(sagemaker, s3, arn: str, current_arn: str) -> str:
    """The PR description for promoting an Approved package (raises NotApproved)."""
    package = check(sagemaker, arn)
    bucket, key = evaluation_location(package)
    evaluation = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    return render_pr_body(package, evaluation, current_arn)


# --- the registry --------------------------------------------------------------------
def check(sagemaker, arn: str) -> dict:
    """Describe the package; raise NotApproved unless it may be deployed."""
    if parse_arn(arn)["group"] != GROUP:
        raise NotApproved(f"{arn} is not in the {GROUP} group")
    package = sagemaker.describe_model_package(ModelPackageName=arn)
    status = package["ModelApprovalStatus"]
    if status != "Approved":
        raise NotApproved(
            f"{GROUP}/{package['ModelPackageVersion']} is {status} - "
            "approve it in the registry before it can be deployed"
        )
    return package


def serving(sagemaker, endpoint_name: str) -> str:
    """The model package ARN the endpoint is ACTUALLY serving right now."""
    from botocore.exceptions import ClientError

    endpoint = sagemaker.describe_endpoint(EndpointName=endpoint_name)
    status, failure = endpoint["EndpointStatus"], endpoint.get("FailureReason")
    if status != "InService":
        raise NotServing(
            f"endpoint {endpoint_name} is {status}" + (f": {failure}" if failure else "")
        )
    config_name = endpoint["EndpointConfigName"]
    try:
        config = sagemaker.describe_endpoint_config(EndpointConfigName=config_name)
        model_name = config["ProductionVariants"][0]["ModelName"]
        container = sagemaker.describe_model(ModelName=model_name)["PrimaryContainer"]
    except ClientError as err:
        raise NotServing(
            f"endpoint {endpoint_name} runs config {config_name}, which (or whose model) no "
            "longer exists - a deployment that did not complete was reported as complete"
            + (f". Last failure: {failure}" if failure else "")
        ) from err
    return container.get("ModelPackageName", "")


def verify(sagemaker, endpoint_name: str, expected_arn: str, previous_arn: str = "") -> str:
    """Raise NotServing unless the endpoint serves expected_arn."""
    actual = serving(sagemaker, endpoint_name)
    if actual != expected_arn:
        failure = sagemaker.describe_endpoint(EndpointName=endpoint_name).get("FailureReason")
        rolled_back = previous_arn and actual == previous_arn
        raise NotServing(
            (
                f"the rollout of {expected_arn} was ROLLED BACK - the endpoint is serving the "
                f"last-known-good {actual}. Revert the promotion commit to bring git back in line"
                if rolled_back
                else f"endpoint serves {actual or 'an unregistered model'}, but "
                f"model.auto.tfvars says {expected_arn}"
            )
            + (f". Last failure: {failure}" if failure else "")
        )
    return actual


# --- command line --------------------------------------------------------------------
def parse(argv):
    p = argparse.ArgumentParser(prog="python -m fraudstream.promotion")
    sub = p.add_subparsers(dest="command", required=True)
    pr = sub.add_parser("promote", help="point model.auto.tfvars at an Approved version")
    pr.add_argument("--version", type=int, required=True)
    pb = sub.add_parser("pr-body", help="print the promotion PR's description for a version")
    pb.add_argument("--version", type=int, required=True)
    ck = sub.add_parser("check", help="exit 1 unless the deployed version is Approved")
    vf = sub.add_parser("verify", help="exit 1 unless the endpoint serves the version in the file")
    vf.add_argument("--endpoint", default="fs-fraud")
    vf.add_argument(
        "--record-champion",
        metavar="PARAMETER",
        help="once verified, write the serving version's ARN to this SSM parameter - "
        "the champion the training pipeline compares challengers with",
    )
    for parser in (pr, pb, ck, vf):
        parser.add_argument("--file", type=Path, default=TFVARS)
    return p.parse_args(argv)


def main(argv: list[str] | None = None, sagemaker=None, s3=None, ssm=None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    text = args.file.read_text()
    current, previous = read_arn(text), read_previous(text)
    target = (
        with_version(current, args.version) if args.command in ("promote", "pr-body") else current
    )
    if sagemaker is None:
        import boto3

        sagemaker = boto3.client("sagemaker", region_name=parse_arn(target)["region"])

    if args.command == "pr-body":
        if s3 is None:
            import boto3

            s3 = boto3.client("s3", region_name=parse_arn(target)["region"])
        try:
            print(pr_body(sagemaker, s3, target, current), end="")
        except NotApproved as err:
            print(f"REFUSED: {err}", file=sys.stderr)
            return 1
        return 0

    if args.command == "verify":
        try:
            verify(sagemaker, args.endpoint, target, previous)
        except NotServing as err:
            print(f"NOT SERVING: {err}")
            return 1
        print(f"OK: {args.endpoint} is serving {GROUP}/{parse_arn(target)['version']}")
        if args.record_champion:
            if ssm is None:
                import boto3

                ssm = boto3.client("ssm", region_name=parse_arn(target)["region"])
            ssm.put_parameter(
                Name=args.record_champion, Value=target, Type="String", Overwrite=True
            )
            print(f"Recorded {target} as the champion in {args.record_champion}")
        return 0

    try:
        package = check(sagemaker, target)
    except NotApproved as err:
        print(f"REFUSED: {err}")
        return 1

    version = package["ModelPackageVersion"]
    if args.command == "check":
        print(f"OK: {GROUP}/{version} is Approved")
        return 0

    if target == current:
        print(f"{GROUP}/{version} is already the deployed version - nothing to change")
        return 0
    args.file.write_text(render(package, previous_arn=current))
    print(f"Updated {args.file}: {GROUP}/{parse_arn(current)['version']} -> {version}")
    print(f"Kept {GROUP}/{parse_arn(current)['version']} as last-known-good for rollbacks.")
    print("Next: commit it on a branch and open a PR - the plan shows the endpoint change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
