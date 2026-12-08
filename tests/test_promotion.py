"""tests/test_promotion.py - checks that only Approved models can be promoted.

What: reading and rewriting model.auto.tfvars (round trip, exactly one ARN), the
      approval check (Approved passes; Pending, Rejected and another group's
      package are refused), and the command line end to end with a fake registry:
      promote rewrites the file only for an Approved version, check exits 1 for
      an unapproved one, and verify exits 1 whenever the live endpoint isn't
      serving the version in the file (rolled back, left on deleted objects, or
      still updating). promote keeps the replaced version as last-known-good,
      and verify says plainly when a rollout was rolled back to it. pr-body
      writes the promotion PR's description from the run's evaluation.json, and
      refuses an unapproved version. A successful verify can record the serving
      version as the champion (SSM); a failed one records nothing.
Why:  this is the guard between "a model passed the gate" and "customers are
      scored by it". A bug here would let an unreviewed model into production.
"""

import io
import json
from datetime import UTC, datetime

import pytest

from fraudstream.promotion import (
    NotApproved,
    check,
    evaluation_location,
    main,
    parse_arn,
    read_arn,
    render,
)

ARN1 = "arn:aws:sagemaker:us-east-1:123456789012:model-package/fs-fraud-detection/1"
ARN2 = ARN1[:-1] + "2"


class FakeRegistry:
    def __init__(self, statuses):
        self.statuses = statuses  # version -> status

    def describe_model_package(self, ModelPackageName):
        version = parse_arn(ModelPackageName)["version"]
        return {
            "ModelPackageArn": ModelPackageName,
            "ModelPackageVersion": version,
            "ModelApprovalStatus": self.statuses[version],
            "ModelPackageDescription": "run-x: test PR-AUC 0.81, recall 0.72 at 77 alerts/day",
            "LastModifiedTime": datetime(2026, 11, 13, tzinfo=UTC),
            "CustomerMetadataProperties": {"run_id": "run-x", "git_commit": "abc123" * 6},
        }


def tfvars(tmp_path, arn=ARN1):
    path = tmp_path / "model.auto.tfvars"
    path.write_text(f'# header\nmodel_package_arn = "{arn}"\n')
    return path


def test_render_round_trips_and_explains_the_version():
    package = FakeRegistry({2: "Approved"}).describe_model_package(ARN2)
    text = render(package)
    assert read_arn(text) == ARN2
    assert "# Version 2: run-x: test PR-AUC 0.81" in text
    assert "13 Nov 2026" in text


def test_exactly_one_arn_line_is_required():
    with pytest.raises(ValueError):
        read_arn("# no arn here\n")
    with pytest.raises(ValueError):
        read_arn(f'model_package_arn = "{ARN1}"\nmodel_package_arn = "{ARN2}"\n')


def test_only_approved_packages_pass():
    registry = FakeRegistry({1: "Approved", 2: "PendingManualApproval", 3: "Rejected"})
    assert check(registry, ARN1)["ModelPackageVersion"] == 1
    for arn in (ARN2, ARN1[:-1] + "3"):
        with pytest.raises(NotApproved):
            check(registry, arn)
    with pytest.raises(NotApproved):
        check(registry, ARN1.replace("fs-fraud-detection", "someone-else"))


def test_promote_rewrites_the_file_only_when_approved(tmp_path):
    path = tfvars(tmp_path)
    pending = FakeRegistry({1: "Approved", 2: "PendingManualApproval"})
    assert main(["promote", "--version", "2", "--file", str(path)], pending) == 1
    assert read_arn(path.read_text()) == ARN1  # untouched

    approved = FakeRegistry({1: "Approved", 2: "Approved"})
    assert main(["promote", "--version", "2", "--file", str(path)], approved) == 0
    assert read_arn(path.read_text()) == ARN2


def test_check_fails_for_an_unapproved_deployed_version(tmp_path):
    path = tfvars(tmp_path, ARN2)
    assert main(["check", "--file", str(path)], FakeRegistry({2: "Approved"})) == 0
    assert main(["check", "--file", str(path)], FakeRegistry({2: "Rejected"})) == 1


# --- verify: is the endpoint really serving what git says? --------------------------
class FakeEndpoint:
    """describe_endpoint -> config -> model -> package, with optional deleted objects."""

    def __init__(self, serving_arn, status="InService", failure=None, deleted=()):
        self.serving_arn, self.status, self.failure, self.deleted = (
            serving_arn,
            status,
            failure,
            set(deleted),
        )

    def describe_endpoint(self, EndpointName):
        ep = {"EndpointStatus": self.status, "EndpointConfigName": "cfg-live"}
        return {**ep, "FailureReason": self.failure} if self.failure else ep

    def describe_endpoint_config(self, EndpointConfigName):
        if "config" in self.deleted:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "ValidationException"}}, "DescribeEndpointConfig")
        return {"ProductionVariants": [{"ModelName": "model-live"}]}

    def describe_model(self, ModelName):
        return {"PrimaryContainer": {"ModelPackageName": self.serving_arn}}


def test_verify_passes_when_the_endpoint_serves_the_file(tmp_path):
    path = tfvars(tmp_path, ARN2)
    assert main(["verify", "--file", str(path)], FakeEndpoint(ARN2)) == 0


class FakeParameters:
    def __init__(self):
        self.put = []

    def put_parameter(self, **request):
        self.put.append(request)


def test_verify_records_the_serving_version_as_the_champion(tmp_path):
    path, ssm = tfvars(tmp_path, ARN2), FakeParameters()
    argv = ["verify", "--file", str(path), "--record-champion", "/fs/model/champion"]
    assert main(argv, FakeEndpoint(ARN2), ssm=ssm) == 0
    assert ssm.put == [
        {"Name": "/fs/model/champion", "Value": ARN2, "Type": "String", "Overwrite": True}
    ]


def test_a_failed_verify_records_nothing(tmp_path):
    path, ssm = tfvars(tmp_path, ARN2), FakeParameters()
    argv = ["verify", "--file", str(path), "--record-champion", "/fs/model/champion"]
    assert main(argv, FakeEndpoint(ARN1, failure="rolled back"), ssm=ssm) == 1
    assert ssm.put == []  # the champion stays the model that is really serving


def test_verify_catches_a_rollout_that_silently_stayed_on_the_old_model(tmp_path):
    path = tfvars(tmp_path, ARN2)
    rolled_back = FakeEndpoint(ARN1, failure="role cannot DescribeAlarms")
    assert main(["verify", "--file", str(path)], rolled_back) == 1


def test_verify_catches_an_endpoint_left_on_deleted_objects(tmp_path):
    path = tfvars(tmp_path, ARN2)
    assert main(["verify", "--file", str(path)], FakeEndpoint(ARN1, deleted={"config"})) == 1


def test_verify_fails_while_the_endpoint_is_not_in_service(tmp_path):
    path = tfvars(tmp_path, ARN2)
    assert main(["verify", "--file", str(path)], FakeEndpoint(ARN2, status="Updating")) == 1


# --- last-known-good -------------------------------------------------------------------
def test_promote_keeps_the_replaced_version_as_last_known_good(tmp_path):
    from fraudstream.promotion import read_previous

    path = tfvars(tmp_path)  # serving v1, no previous
    assert read_previous(path.read_text()) == ""
    assert (
        main(
            ["promote", "--version", "2", "--file", str(path)],
            FakeRegistry({1: "Approved", 2: "Approved"}),
        )
        == 0
    )
    text = path.read_text()
    assert read_arn(text) == ARN2
    assert read_previous(text) == ARN1


def test_verify_names_a_rollback_to_last_known_good(tmp_path, capsys):
    path = tmp_path / "model.auto.tfvars"
    path.write_text(f'model_package_arn = "{ARN2}"\nprevious_model_package_arn = "{ARN1}"\n')
    assert main(["verify", "--file", str(path)], FakeEndpoint(ARN1)) == 1
    assert "ROLLED BACK" in capsys.readouterr().out


EVALUATION = {
    "run_id": "run-x",
    "challenger": {
        "pr_auc": 0.6975,
        "recall": 0.7374,
        "precision": 0.6562,
        "alerts_per_day": 111.2,
        "threshold": 0.519453,
    },
    "champion": {
        "version": 1,
        "pr_auc": 0.605,
        "recall": 0.6162,
        "precision": 0.5459,
        "alerts_per_day": 111.8,
        "threshold": 0.942419,
    },
    "gate": {
        "passed": True,
        "checks": [
            {"check": "pr_auc vs champion", "value": 0.6975, "required": 0.585, "passed": True}
        ],
    },
}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects  # (bucket, key) -> dict
        self.read = []

    def get_object(self, Bucket, Key):
        self.read.append((Bucket, Key))
        return {"Body": io.BytesIO(json.dumps(self.objects[(Bucket, Key)]).encode())}


def test_evaluation_is_read_from_the_run_that_made_the_package():
    package = FakeRegistry({2: "Approved"}).describe_model_package(ARN2)
    assert evaluation_location(package) == (
        "fs-artefacts-123456789012",
        "models/fraud-pipeline/runs/run-x/evaluation/evaluation.json",
    )


def test_pr_body_carries_the_gate_evidence(tmp_path, capsys):
    s3 = FakeS3(
        {
            evaluation_location(
                FakeRegistry({2: "Approved"}).describe_model_package(ARN2)
            ): EVALUATION
        }
    )
    path = tfvars(tmp_path)
    code = main(
        ["pr-body", "--version", "2", "--file", str(path)], FakeRegistry({2: "Approved"}), s3
    )
    body = capsys.readouterr().out

    assert code == 0
    assert "Promotes **fs-fraud-detection v2** to the endpoint, replacing v1." in body
    assert "| PR-AUC | 0.6975 | 0.6050 |" in body
    assert "| Challenger (v2) | Champion (v1) |" in body
    assert "Gate: **passed**" in body
    assert "| pr_auc vs champion | 0.6975 | 0.585 | yes |" in body
    assert path.read_text() == f'# header\nmodel_package_arn = "{ARN1}"\n'  # file untouched


def test_pr_body_refuses_an_unapproved_version(tmp_path, capsys):
    s3 = FakeS3({})
    code = main(
        ["pr-body", "--version", "2", "--file", str(tfvars(tmp_path))],
        FakeRegistry({2: "PendingManualApproval"}),
        s3,
    )
    assert code == 1
    assert "REFUSED" in capsys.readouterr().err
    assert not s3.read  # never even looked for the evidence
