"""tests/test_register_dr_model.py - checks the DR model registration script.

What: with a fake S3 (the replicated artefacts) and a fake registry, the script
      registers the run with the us-west-2 XGBoost image and replica S3 paths,
      records where it was restored from, and does nothing the second time.
Why:  in a disaster this runs once, under pressure - it must only ever touch
      the DR region and must be safe to re-run.
"""

import io
import json
import runpy
from pathlib import Path

import pytest

METRICS = {
    "run_id": "run123",
    "created_at": "2026-12-04T21:41:02Z",
    "code": {"git_commit": "b2bed649c6dd"},
    "data": {
        "dataset": "live/v2",
        "dataset_fingerprint": "abc123",
        "feature_schema_version": 1,
        "features": ["log_amount", "hour_of_day"],
    },
    "training": {"xgboost_version": "3.0.5", "trees_used": 120},
    "evaluation": {
        "alert_budget": {"threshold": 0.519, "alert_rate": 0.005},
        "test": {"pr_auc": 0.6975, "recall": 0.7374, "precision": 0.6562, "alerts_per_day": 111.2},
    },
}
BUCKET = "fs-artefacts-831547420318-us-west-2"
MODEL_KEY = "models/fraud-pipeline/runs/run123/model/pipelines-run123-Train-x/output/model.tar.gz"


def script():
    path = Path(__file__).parents[1] / "scripts" / "dr" / "register_dr_model.py"
    return runpy.run_path(str(path))


class FakeS3:
    def __init__(self, model_keys):
        self.model_keys = model_keys

    def get_object(self, Bucket, Key):
        assert Bucket == BUCKET and Key.endswith("/evaluation/metrics.json")
        return {"Body": io.BytesIO(json.dumps(METRICS).encode())}

    def get_paginator(self, name):
        keys = self.model_keys

        class Pages:
            def paginate(self, Bucket, Prefix):
                assert Bucket == BUCKET
                return [{"Contents": [{"Key": k} for k in keys if k.startswith(Prefix)]}]

        return Pages()


class FakeRegistry:
    def __init__(self):
        self.packages = {}

    def get_paginator(self, name):
        packages = self.packages

        class Pages:
            def paginate(self, ModelPackageGroupName):
                return [{"ModelPackageSummaryList": [{"ModelPackageArn": a} for a in packages]}]

        return Pages()

    def describe_model_package(self, ModelPackageName):
        req = self.packages[ModelPackageName]
        return {
            "CustomerMetadataProperties": req["CustomerMetadataProperties"],
            "ModelApprovalStatus": req["ModelApprovalStatus"],
        }

    def create_model_package(self, **request):
        arn = f"arn:aws:sagemaker:us-west-2:831547420318:model-package/fs-fraud-detection/{len(self.packages) + 1}"
        self.packages[arn] = request
        return {"ModelPackageArn": arn}


def test_registers_with_dr_image_and_replica_paths_once(capsys):
    s3, registry = FakeS3([MODEL_KEY]), FakeRegistry()
    main = script()["main"]
    args = ["run123", "--approve", "--source", "us-east-1 fs-fraud-detection/9"]

    assert main(args, s3=s3, sagemaker=registry) == 0
    ((arn, request),) = registry.packages.items()
    container = request["InferenceSpecification"]["Containers"][0]
    assert container["Image"].startswith("246618743249.dkr.ecr.us-west-2.amazonaws.com/")
    assert container["ModelDataUrl"] == f"s3://{BUCKET}/{MODEL_KEY}"
    assert request["ModelApprovalStatus"] == "Approved"
    assert (
        request["CustomerMetadataProperties"]["restored_from"] == "us-east-1 fs-fraud-detection/9"
    )
    assert request["ModelPackageDescription"].startswith("DR copy.")
    assert "Registered " + arn in capsys.readouterr().out

    assert main(args, s3=s3, sagemaker=registry) == 0  # second run: same version, nothing new
    assert len(registry.packages) == 1
    assert "Already registered" in capsys.readouterr().out


def test_refuses_when_the_model_file_is_missing_or_ambiguous():
    main = script()["main"]
    for keys in ([], [MODEL_KEY, MODEL_KEY.replace("Train-x", "Train-y")]):
        with pytest.raises(SystemExit, match="expected one model.tar.gz"):
            main(["run123"], s3=FakeS3(keys), sagemaker=FakeRegistry())
