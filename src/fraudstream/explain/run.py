"""fraudstream.explain.run - explains a batch of transactions and writes a report.

What:
  load_model()    a trained model from model.json, model.tar.gz (local or s3://)
  from_dataset()  the TEST days of a dataset version, with features and the answer
  from_archive()  scored records from the S3 archive for some hours - the features
                  the consumer actually built, the score and alert it decided
  explain()       SHAP values -> reason codes for every alert, plus global
                  importance over all rows and over alerts only
  write_report()  alerts.jsonl, importance.md and summary.json in one folder
Why two sources:
  - dataset: no AWS at all, and the answer (is_fraud) is known, so the report
    can show which alerts were real fraud. Only the test days are explained:
    rows the model never saw while training or choosing its threshold.
  - archive: what really happened live. The stored features are exactly what
    the model was given (no rebuilding history), and the stored alert is the
    decision that was actually made.
Concept: PROVE YOU ARE EXPLAINING THE RIGHT MODEL. An explanation from the wrong
  model is fluent and wrong. For archive records the score is recomputed from
  the stored features with the model given here and compared with the score
  the endpoint returned; if they don't match, the report is refused. A window
  that spans a promotion holds records from two models, so one must be chosen.
"""

from __future__ import annotations

import gzip
import json
import math
import tarfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from fraudstream.explain.reasons import (
    BASE_VALUE,
    REASON_GROUPS,
    contributions,
    global_importance,
    group,
    reason_codes,
)
from fraudstream.features import FEATURE_COLUMNS

SAGEMAKER_MODEL_FILE = "xgboost-model"  # the file inside a SageMaker model.tar.gz
SCORE_TOLERANCE = 1e-3  # endpoint scores travel as CSV text, so allow tiny rounding


class WrongModelError(Exception):
    """The model given doesn't reproduce the scores in the archive."""


# --- inputs -----------------------------------------------------------------------
def load_model(path: str, s3=None, workdir: Path = Path("/tmp")):
    """An xgboost.Booster from model.json or model.tar.gz, local or s3://bucket/key."""
    import xgboost as xgb  # training extra only

    if path.startswith("s3://"):
        bucket, _, key = path[5:].partition("/")
        if s3 is None:
            import boto3

            s3 = boto3.client("s3")
        local = workdir / Path(key).name
        s3.download_file(bucket, key, str(local))
        path = str(local)
    if path.endswith(".tar.gz"):
        with tarfile.open(path) as tar:
            (member,) = [m for m in tar.getmembers() if Path(m.name).name == SAGEMAKER_MODEL_FILE]
            raw = bytearray(tar.extractfile(member).read())
    else:
        raw = bytearray(Path(path).read_bytes())
    booster = xgb.Booster()
    booster.load_model(raw)
    return booster


def run_metrics(model_path: str) -> dict | None:
    """metrics.json next to a local model file (threshold, gain importance), if there is one."""
    if model_path.startswith("s3://"):
        return None
    file = Path(model_path).parent / "metrics.json"
    return json.loads(file.read_text()) if file.exists() else None


def from_dataset(folder: Path) -> pd.DataFrame:
    """The test days of a dataset version: transaction_id, the features, is_fraud."""
    from fraudstream.storage import load_version
    from fraudstream.training.data import LABEL, prepare

    dataset, manifest = load_version(Path(folder))
    test = prepare(dataset, manifest).test
    return test[["transaction_id", *FEATURE_COLUMNS, LABEL]].reset_index(drop=True)


def from_archive(s3, bucket: str, prefixes: list[str], model_version: int | None) -> pd.DataFrame:
    """Archived scored records, each transaction once: id, features, score, alert, model."""
    from fraudstream.simulator.replay import _keys

    seen: dict[str, dict] = {}
    for prefix in prefixes:
        for key in _keys(s3, bucket, prefix):
            body = gzip.decompress(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            for line in body.decode().splitlines():
                if line.strip():
                    record = json.loads(line)
                    seen.setdefault(record["transaction_id"], record)  # first copy wins
    rows = [
        {
            "transaction_id": r["transaction_id"],
            **{f: r["features"].get(f) for f in FEATURE_COLUMNS},
            "score": r["score"],
            "alert": r["alert"],
            "model_version": r["model_version"],
        }
        for r in seen.values()
    ]
    table = pd.DataFrame(
        rows, columns=["transaction_id", *FEATURE_COLUMNS, "score", "alert", "model_version"]
    )
    table[FEATURE_COLUMNS] = table[FEATURE_COLUMNS].astype(float)  # None -> NaN (missing)

    versions = sorted(table["model_version"].unique().tolist())
    if model_version is None and len(versions) > 1:
        raise WrongModelError(f"window holds records from model versions {versions}: choose one")
    if model_version is not None:
        table = table[table["model_version"] == model_version]
    return table.reset_index(drop=True)


# --- the work ---------------------------------------------------------------------
@dataclass
class Report:
    rows: int
    alerts: list[dict]  # one per alert: id, score, reasons (and is_fraud if known)
    importance_all: pd.DataFrame
    importance_alerts: pd.DataFrame
    base_value: float
    gain: pd.Series | None  # training-time gain importance by reason, if known
    score_gap: float | None  # archive only: worst |recomputed - archived| score


def explain(
    booster, table: pd.DataFrame, threshold: float | None = None, top_k: int = 3, gain=None
) -> Report:
    """Reason codes for every alert and importance over all rows and alerts only.

    Alerts come from the table's own 'alert' column (archive: the real decision)
    or, if it has none, from score >= threshold (dataset).
    """
    contribs = contributions(booster, table)
    margin = contribs.sum(axis=1).to_numpy()
    score = 1 / (1 + np.exp(-margin))

    score_gap = None
    if "score" in table:
        score_gap = float(np.abs(score - table["score"].to_numpy()).max()) if len(table) else 0.0
        if score_gap > SCORE_TOLERANCE:
            raise WrongModelError(
                f"this model's scores differ from the archived ones by up to {score_gap:.4f}: "
                "it isn't the model that made these decisions"
            )
        is_alert = table["alert"].astype(bool).to_numpy()
    else:
        if threshold is None:
            raise ValueError("a threshold is needed when the rows have no alert decision")
        is_alert = score >= threshold

    grouped = group(contribs)
    alerts = []
    for i in np.flatnonzero(is_alert):
        alert = {
            "transaction_id": table["transaction_id"].iloc[i],
            "score": round(float(score[i]), 4),
            "reasons": reason_codes(grouped.iloc[i], table.iloc[i], top_k=top_k),
        }
        if "is_fraud" in table:
            alert["is_fraud"] = bool(table["is_fraud"].iloc[i])
        alerts.append(alert)

    return Report(
        rows=len(table),
        alerts=sorted(alerts, key=lambda a: -a["score"]),
        importance_all=global_importance(grouped),
        importance_alerts=global_importance(grouped[is_alert]),
        base_value=float(contribs[BASE_VALUE].iloc[0]) if len(table) else math.nan,
        gain=gain,
        score_gap=score_gap,
    )


def gain_by_reason(metrics: dict | None) -> pd.Series | None:
    """Training-time gain importance (metrics.json) added up into the same reasons."""
    if not metrics:
        return None
    gain = metrics["training"]["feature_importance"]
    return pd.Series(
        {reason: sum(gain.get(f, 0.0) for f in cols) for reason, cols in REASON_GROUPS.items()}
    )


# --- output -----------------------------------------------------------------------
def write_report(report: Report, out: Path, source: dict) -> dict:
    """alerts.jsonl, importance.md and summary.json in out/. Returns the summary."""
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "alerts.jsonl", "w") as f:
        f.writelines(json.dumps(alert) + "\n" for alert in report.alerts)

    labelled = [a for a in report.alerts if "is_fraud" in a]
    summary = {
        "source": source,
        "rows": report.rows,
        "alerts": len(report.alerts),
        "alerts_that_were_fraud": sum(a["is_fraud"] for a in labelled) if labelled else None,
        "base_value_log_odds": round(report.base_value, 4),
        "worst_score_gap": report.score_gap,
        "top_reason_all": _top(report.importance_all),
        "top_reason_alerts": _top(report.importance_alerts),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (out / "importance.md").write_text(_markdown(report, summary))
    return summary


def _top(table: pd.DataFrame) -> str | None:
    return None if table.empty or table["mean_abs_shap"].isna().all() else str(table.index[0])


def _markdown(report: Report, summary: dict) -> str:
    table = pd.DataFrame(
        {
            "all rows: mean abs SHAP": report.importance_all["mean_abs_shap"],
            "all rows: share": report.importance_all["share"],
            "alerts: mean abs SHAP": report.importance_alerts["mean_abs_shap"],
            "alerts: share": report.importance_alerts["share"],
        }
    )
    if report.gain is not None:
        table["training gain: share"] = report.gain
    table = table.sort_values("alerts: mean abs SHAP", ascending=False)

    lines = [
        "# SHAP importance report",
        "",
        f"Source: `{json.dumps(summary['source'])}`",
        f"Rows explained: {summary['rows']:,}. Alerts: {summary['alerts']:,}"
        + (
            f" ({summary['alerts_that_were_fraud']:,} were real fraud)."
            if summary["alerts_that_were_fraud"] is not None
            else "."
        ),
        (
            f"Base value: {summary['base_value_log_odds']} log-odds (re-weighted by "
            "scale_pos_weight, so not the fraud rate)."
        ),
        "",
        "| reason | " + " | ".join(table.columns) + " |",
        "|---|" + "---:|" * len(table.columns),
    ]
    for reason, row in table.iterrows():
        cells = " | ".join("-" if pd.isna(v) else f"{v:.3f}" for v in row)
        lines.append(f"| {reason} | {cells} |")
    lines += [
        "",
        "Mean abs SHAP is in log-odds. Share = that reason's part of the column total.",
        "Training gain comes from the model's training record: how much splits on a",
        "reason improved the training loss, not how much it moves these scores.",
        "",
    ]
    return "\n".join(lines)
