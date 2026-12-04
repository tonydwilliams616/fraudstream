"""fraudstream.retrain.trigger - reads retrain requests and starts a retrain when ready.

What: run() is one pass of the retrain check:
        1. read the open retrain requests from SQS (each is the EventBridge event
           for "fs-data-drift went into ALARM"); none -> nothing to do
        2. find the drift window and the session (plan.drift_window), and read
           the simulated time the drift was seen from (the first archived
           transaction of that window) and the session's newest transaction
           (the cut-off)
        3. not ready yet (plan.readiness) -> put the requests back and stop
        4. a training run already going -> put the requests back and stop
        5. build live/vN from the session (fraudstream.feedback), start the
           training pipeline on it, skipping the pre-drift days, and DELETE the
           requests: one drift episode, one retrain
Why the request waits on the queue: SQS keeps state between runs, so this job
      remembers nothing itself. "Put back" means making the messages visible
      again at once, so the next run sees them.
Safety: --dry-run reads everything and builds nothing, starts nothing, deletes
      nothing. The build and the start happen BEFORE the delete: if either
      fails, the request stays on the queue and the next run tries again.
"""

from __future__ import annotations

import gzip
import json
import logging
import time
from argparse import Namespace
from datetime import date, datetime

import pandas as pd

from fraudstream.monitoring.check import _keys
from fraudstream.pipeline.definition import PIPELINE_NAME
from fraudstream.retrain import plan

log = logging.getLogger("fraudstream.retrain")

VISIBILITY_SECONDS = 900  # hidden from other readers while this run works on them
REPLAY_GAP = pd.Timedelta(hours=1)  # simulated time; a newest file further behind = a replay


# --- the request queue ------------------------------------------------------------------
def receive_requests(sqs, queue_url: str) -> list[dict]:
    """Every open request: [{receipt, alarm_at}]. Unreadable messages are dropped."""
    requests = []
    while True:
        batch = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            VisibilityTimeout=VISIBILITY_SECONDS,
            WaitTimeSeconds=1,
        ).get("Messages", [])
        if not batch:
            return requests
        for message in batch:
            try:
                requests.append(
                    {
                        "receipt": message["ReceiptHandle"],
                        "alarm_at": plan.alarm_time(message["Body"]),
                    }
                )
            except (ValueError, KeyError) as error:
                log.warning("dropping a message that isn't a drift alarm: %s", error)
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])


def put_back(sqs, queue_url: str, requests: list[dict]) -> None:
    for r in requests:
        sqs.change_message_visibility(
            QueueUrl=queue_url, ReceiptHandle=r["receipt"], VisibilityTimeout=0
        )


def close(sqs, queue_url: str, requests: list[dict]) -> None:
    for r in requests:
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=r["receipt"])


# --- the archive ----------------------------------------------------------------------
def _timestamps(s3, bucket: str, key: str) -> pd.Series:
    body = gzip.decompress(s3.get_object(Bucket=bucket, Key=key)["Body"].read()).decode()
    values = [json.loads(line)["timestamp"] for line in body.splitlines() if line.strip()]
    return pd.to_datetime(pd.Series(values), utc=True, format="ISO8601")


def seen_from(s3, bucket: str, window: datetime, prefix: str = "scored") -> pd.Timestamp:
    """Simulated time of the first transaction archived in the drift window."""
    keys = sorted(_keys(s3, bucket, f"{prefix}/dt={window:%Y-%m-%d}/hour={window:%H}/"))
    if not keys:
        raise LookupError(f"no archive files for the drift window {window:%Y-%m-%d %H}:00")
    return _timestamps(s3, bucket, keys[0]).min()  # file names start with the time written


def session_cutoff(s3, bucket: str, day: date, prefix: str = "scored") -> tuple[pd.Timestamp, bool]:
    """How far the session has got in simulated time, and whether a replay was seen.

    The cutoff is the LATEST simulated time in ANY archive file of the session -
    a watermark that never goes backwards. Not the newest file's time: a
    restarted simulator replays the day from simulated midnight, so after a
    restart the newest files hold EARLY times, and the session would look as if
    it had barely started. The replayed copies themselves are harmless: they
    reuse the original transaction IDs, and the builder keeps the first copy.
    Returns (cutoff, replay_detected): replay_detected is True when the newest
    file is more than REPLAY_GAP behind the cutoff - the clock went backwards.
    """
    keys = sorted(_keys(s3, bucket, f"{prefix}/dt={day:%Y-%m-%d}/"))  # hour=HH/<time>-...
    if not keys:
        raise LookupError(f"no archive files for the session {day}")
    latest = [_timestamps(s3, bucket, key).max() for key in keys]
    cutoff, newest = max(latest), latest[-1]
    replayed = newest < cutoff - REPLAY_GAP
    if replayed:
        log.warning(
            "simulated clock went backwards: newest archive file is at %s, the session "
            "reached %s - the simulator probably restarted and is replaying the day; "
            "keeping %s as the cutoff",
            newest.isoformat(),
            cutoff.isoformat(),
            cutoff.isoformat(),
        )
    return cutoff, replayed


# --- the datasets bucket and the pipeline ------------------------------------------------
def existing_versions(s3, bucket: str, name: str = "live") -> list[str]:
    page = s3.list_objects_v2(Bucket=bucket, Prefix=f"{name}/", Delimiter="/")
    return [p["Prefix"].removeprefix(f"{name}/").strip("/") for p in page.get("CommonPrefixes", [])]


def pipeline_busy(sagemaker) -> bool:
    runs = sagemaker.list_pipeline_executions(
        PipelineName=PIPELINE_NAME, SortBy="CreationTime", SortOrder="Descending", MaxResults=10
    )["PipelineExecutionSummaries"]
    return any(r.get("PipelineExecutionStatus") in ("Executing", "Stopping") for r in runs)


def start_retrain(sagemaker, version: str, skip: int, train_days: int, valid_days: int) -> str:
    params = {
        "DatasetPrefix": "live",
        "DatasetVersion": version,
        "TrainDays": str(train_days),
        "ValidDays": str(valid_days),
        "SkipDays": str(skip),
        # GitCommit is left to the pipeline's default: the commit last published
    }
    response = sagemaker.start_pipeline_execution(
        PipelineName=PIPELINE_NAME,
        PipelineExecutionDisplayName=f"drift-retrain-{version}-{int(time.time())}",
        PipelineExecutionDescription="Started by the retrain check after a data drift alarm",
        PipelineParameters=[{"Name": k, "Value": v} for k, v in params.items()],
    )
    return response["PipelineExecutionArn"]


# --- one pass ------------------------------------------------------------------------------
def run(
    sqs,
    s3,
    sagemaker,
    build,
    queue_url: str,
    scored_bucket: str,
    datasets_bucket: str,
    reference: str,
    train_days: int = plan.TRAIN_DAYS,
    valid_days: int = plan.VALID_DAYS,
    dry_run: bool = False,
) -> dict:
    """One pass of the retrain check. `build` is fraudstream.feedback's build(args, s3)."""
    requests = receive_requests(sqs, queue_url)
    if not requests:
        return {"action": "none", "reason": "no open retrain request"}

    alarm_at = min(r["alarm_at"] for r in requests)  # the first alarm of this episode
    window = plan.drift_window(alarm_at)
    session = window.date()
    seen = seen_from(s3, scored_bucket, window)
    cutoff, replayed = session_cutoff(s3, scored_bucket, session)
    ready = plan.readiness(seen, cutoff, train_days, valid_days)
    summary = {
        "requests": len(requests),
        "alarm_at": alarm_at.isoformat(),
        "drift_window": f"{window:%Y-%m-%d %H}:00",
        "session": f"{session}",
        "drift_seen_from": seen.isoformat(),
        "cutoff": cutoff.isoformat(),
        "replay_detected": replayed,
        **{f"readiness_{k}": v for k, v in ready.as_dict().items()},
    }
    if not ready.ready:
        put_back(sqs, queue_url, requests)
        return {"action": "wait", "reason": "post-drift days not matured yet", **summary}
    if pipeline_busy(sagemaker):
        put_back(sqs, queue_url, requests)
        return {"action": "wait", "reason": "a training run is already going", **summary}

    version = plan.next_version(existing_versions(s3, datasets_bucket))
    report = build(
        Namespace(
            date=f"{session}",
            version=version,
            cutoff=cutoff.isoformat(),
            maturity_days=plan.MATURITY_DAYS,
            reference=reference,
            scored_bucket=scored_bucket,
            datasets_bucket=datasets_bucket,
            dry_run=dry_run,
        ),
        s3,
    )
    skip = plan.skip_days(pd.Timestamp(report["first_timestamp"]), ready.first_day)
    summary.update(dataset=f"live/{version}", skip_days=skip, build=report)
    if dry_run:
        put_back(sqs, queue_url, requests)
        return {"action": "dry-run", "reason": "ready; nothing built or started", **summary}

    arn = start_retrain(sagemaker, version, skip, train_days, valid_days)
    close(sqs, queue_url, requests)
    return {"action": "started", "pipeline_execution": arn, **summary}
