"""tests/test_explain_run.py - checks the offline explanation run.

What: archive records are read once each with missing features as NaN, and a
      window holding two model versions is refused unless one is chosen;
      training gain is added up into the same reasons as SHAP; the report
      files are written. With a real (tiny) XGBoost model: a model loads the
      same from model.json and model.tar.gz, alerts get reasons (with is_fraud
      when the answer is known), and archived scores the model can't
      reproduce are refused. S3 is faked.
Why:  the run's job is to explain the decisions that were really made. Reading
      a duplicate twice, mixing two models' records, or explaining with the
      wrong model would all produce a tidy report that is quietly wrong.
"""

import gzip
import io
import json
import tarfile

import numpy as np
import pandas as pd
import pytest

from fraudstream.explain.__main__ import main
from fraudstream.explain.reasons import REASON_GROUPS
from fraudstream.explain.run import (
    Report,
    WrongModelError,
    explain,
    from_archive,
    gain_by_reason,
    load_model,
    write_report,
)
from fraudstream.features import FEATURE_COLUMNS


class FakeS3:
    def __init__(self, files):
        self.files = files  # key -> list of records

    def get_paginator(self, _name):
        files = self.files

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in files if k.startswith(Prefix)]}]

        return Pages()

    def get_object(self, Bucket, Key):
        body = "\n".join(json.dumps(r) for r in self.files[Key]) + "\n"
        return {"Body": io.BytesIO(gzip.compress(body.encode()))}


def record(txn, version=9, score=0.5, alert=False, **features):
    feats = {f: 1.0 for f in FEATURE_COLUMNS} | features
    return {
        "transaction_id": txn,
        "features": feats,
        "score": score,
        "alert": alert,
        "model_version": version,
    }


PREFIX = "scored/dt=2026-12-16/hour=12/"


def test_archive_reads_each_transaction_once_with_missing_as_nan():
    s3 = FakeS3(
        {
            PREFIX + "a.jsonl.gz": [record("t1", amount_vs_card_mean=None), record("t2")],
            PREFIX + "b.jsonl.gz": [record("t1", score=0.99)],  # a duplicate after a crash
        }
    )
    table = from_archive(s3, "bucket", [PREFIX], model_version=None)
    assert sorted(table["transaction_id"]) == ["t1", "t2"]
    t1 = table[table["transaction_id"] == "t1"].iloc[0]
    assert t1["score"] == 0.5  # first copy wins
    assert np.isnan(t1["amount_vs_card_mean"])


def test_archive_window_with_two_models_needs_a_choice():
    s3 = FakeS3({PREFIX + "a.jsonl.gz": [record("t1", version=9), record("t2", version=10)]})
    with pytest.raises(WrongModelError, match=r"\[9, 10\]"):
        from_archive(s3, "bucket", [PREFIX], model_version=None)
    table = from_archive(s3, "bucket", [PREFIX], model_version=10)
    assert list(table["transaction_id"]) == ["t2"]


def test_training_gain_is_added_up_by_reason():
    gain = {f: 0.0 for f in FEATURE_COLUMNS} | {"amount": 0.2, "log_amount": 0.1, "is_online": 0.7}
    by_reason = gain_by_reason({"training": {"feature_importance": gain}})
    assert by_reason["amount"] == pytest.approx(0.3)
    assert by_reason["online"] == pytest.approx(0.7)
    assert set(by_reason.index) == set(REASON_GROUPS)
    assert gain_by_reason(None) is None


def test_report_files_are_written(tmp_path):
    importance = pd.DataFrame(
        {"mean_abs_shap": [1.0, 0.5], "share": [2 / 3, 1 / 3]}, index=["online", "amount"]
    )
    report = Report(
        rows=10,
        alerts=[{"transaction_id": "t1", "score": 0.97, "reasons": [], "is_fraud": True}],
        importance_all=importance,
        importance_alerts=importance,
        base_value=0.25,
        gain=None,
        score_gap=None,
    )
    summary = write_report(report, tmp_path, {"dataset": "v1"})
    assert summary["alerts_that_were_fraud"] == 1
    assert summary["top_reason_alerts"] == "online"
    assert json.loads((tmp_path / "alerts.jsonl").read_text())["transaction_id"] == "t1"
    assert "| online |" in (tmp_path / "importance.md").read_text()


# --- with a real XGBoost model -------------------------------------------------


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    """A small model where fraud depends almost only on txn_count_10m, saved both ways."""
    xgb = pytest.importorskip("xgboost")  # installed with the train extra (CI, your Mac)
    rng = np.random.default_rng(3)
    n = 2000
    x = pd.DataFrame({f: rng.normal(size=n) for f in FEATURE_COLUMNS})
    y = (x["txn_count_10m"] > 1.5).astype(int)
    booster = xgb.train(
        {"objective": "binary:logistic", "max_depth": 3, "seed": 3},
        xgb.DMatrix(x, label=y),
        num_boost_round=20,
    )
    folder = tmp_path_factory.mktemp("model")
    booster.save_model(folder / "model.json")
    (folder / "xgboost-model").write_bytes((folder / "model.json").read_bytes())  # SageMaker's name
    with tarfile.open(folder / "model.tar.gz", "w:gz") as tar:
        tar.add(folder / "xgboost-model", arcname="xgboost-model")
    table = x.assign(transaction_id=[f"t{i}" for i in range(n)], is_fraud=y)
    return folder, table, xgb


def test_model_loads_the_same_from_json_and_tarball(tiny):
    folder, table, xgb = tiny
    rows = xgb.DMatrix(table[FEATURE_COLUMNS].head(50))
    a = load_model(str(folder / "model.json")).predict(rows)
    b = load_model(str(folder / "model.tar.gz")).predict(rows)
    np.testing.assert_array_equal(a, b)


def test_dataset_alerts_get_reasons_and_the_answer(tiny):
    folder, table, _ = tiny
    report = explain(load_model(str(folder / "model.json")), table, threshold=0.5)
    assert report.alerts, "the planted pattern should raise alerts"
    top = report.alerts[0]
    assert top["reasons"][0]["reason"] == "burst_of_purchases"
    assert "is_fraud" in top
    assert report.importance_alerts.index[0] == "burst_of_purchases"
    assert report.score_gap is None


def test_archive_scores_must_match_the_model(tiny):
    folder, table, xgb = tiny
    booster = load_model(str(folder / "model.json"))
    sample = table.head(100).drop(columns="is_fraud")
    scores = booster.predict(xgb.DMatrix(sample[FEATURE_COLUMNS]))
    archived = sample.assign(score=scores, alert=scores >= 0.5)

    report = explain(booster, archived)  # the real decisions, from the right model
    assert report.score_gap < 1e-3
    assert len(report.alerts) == int((scores >= 0.5).sum())

    with pytest.raises(WrongModelError, match="isn't the model"):
        explain(booster, archived.assign(score=scores * 0.5))


def test_rescore_explains_another_model_on_archived_features(tiny, tmp_path):
    folder, table, _ = tiny
    rows = table.head(300)
    records = [
        record(
            t,
            score=0.123,  # what some OTHER model decided - must be set aside
            alert=False,
            **{f: float(rows.loc[i, f]) for f in FEATURE_COLUMNS},
        )
        for i, t in zip(rows.index, rows["transaction_id"], strict=True)
    ]
    s3 = FakeS3({PREFIX + "a.jsonl.gz": records})
    argv = [
        "--model", str(folder / "model.json"), "--archive-bucket", "bucket",
        "--from", "2026-12-16T12", "--to", "2026-12-16T13", "--out", str(tmp_path),
    ]  # fmt: skip
    with pytest.raises(WrongModelError):  # without --rescore: not the model that decided
        main(argv, s3=s3)
    assert main([*argv, "--rescore", "--threshold", "0.5"], s3=s3) == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["alerts"] > 0  # this model's own alerts, not the archived "no alert"
    assert summary["source"]["rescored_at"] == 0.5
