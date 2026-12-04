"""tests/test_retrain.py - the retrain check: from a drift alarm to one retrain.

What: plan.py's decisions (reading the alarm event, the drift window, the first
      whole post-drift day, readiness, skip days, the next version) and one
      pass of trigger.run() against fake SQS, S3 and SageMaker clients: no
      request does nothing; an unready request waits and goes back on the queue;
      a busy pipeline waits; a ready request builds live/vN, starts the pipeline
      with the right parameters and deletes the request; --dry-run starts
      nothing; junk messages are dropped; a restarted simulator replaying the
      day doesn't move the cut-off backwards, and is reported.
Why:  the retrain check runs unattended and spends money when it acts, so the
      "when" and the "only once" are tested here rather than in a live session.
"""

import gzip
import json
from datetime import UTC, datetime

import pandas as pd
import pytest

from fraudstream.retrain import plan
from fraudstream.retrain.trigger import run

# A session on real date 5 Dec. The alarm rang at 17:07, so the breaching check
# looked at 16:00-17:00; the first transaction archived then was simulated
# 6 Dec 13:00. Training starts at the next simulated midnight, 7 Dec, and needs
# 2 + 1 + 1 days to have matured: ready once the session reaches 14 Dec 00:00.
SESSION = "scored/dt=2026-12-05"
ALARM = "2026-12-05T17:07:30Z"
SEEN = "2026-12-06T13:00:00+00:00"


def ts(value: str) -> pd.Timestamp:
    return pd.Timestamp(value)


def alarm_event(time: str = ALARM, state: str = "ALARM") -> str:
    return json.dumps(
        {
            "source": "aws.cloudwatch",
            "detail-type": "CloudWatch Alarm State Change",
            "time": time,
            "detail": {"alarmName": "fs-data-drift", "state": {"value": state}},
        }
    )


# --- plan --------------------------------------------------------------------------
def test_alarm_time_and_window():
    alarm_at = plan.alarm_time(alarm_event())
    assert alarm_at == datetime(2026, 12, 5, 17, 7, 30, tzinfo=UTC)
    assert plan.drift_window(alarm_at) == datetime(2026, 12, 5, 16, tzinfo=UTC)


def test_only_alarm_state_events_are_requests():
    with pytest.raises(ValueError):
        plan.alarm_time(alarm_event(state="OK"))


def test_training_starts_at_the_next_whole_day():
    assert plan.first_whole_day(ts(SEEN)) == ts("2026-12-07T00:00:00+00:00")
    midnight = ts("2026-12-07T00:00:00+00:00")
    assert plan.first_whole_day(midnight) == midnight  # already whole


@pytest.mark.parametrize(
    "cutoff,ready",
    [
        ("2026-12-13T23:59:00+00:00", False),  # the test day's labels aren't complete yet
        ("2026-12-14T00:00:00+00:00", True),
        ("2026-12-15T08:00:00+00:00", True),
    ],
)
def test_ready_once_every_needed_day_has_matured(cutoff, ready):
    r = plan.readiness(ts(SEEN), ts(cutoff))
    assert r.ready is ready
    assert r.needed_until == ts("2026-12-11T00:00:00+00:00")  # 7 Dec + 2 + 1 + 1 days
    assert r.ready_when_cutoff == ts("2026-12-14T00:00:00+00:00")  # + 3 days maturity


def test_skip_days_and_next_version():
    assert plan.skip_days(ts("2026-12-05T00:01:00+00:00"), ts("2026-12-07T00:00:00+00:00")) == 2
    with pytest.raises(ValueError):
        plan.skip_days(ts("2026-12-08T00:01:00+00:00"), ts("2026-12-07T00:00:00+00:00"))
    assert plan.next_version([]) == "v1"
    assert plan.next_version(["v1", "v10", "v2", "junk"]) == "v11"


# --- fakes ----------------------------------------------------------------------------
class FakeSQS:
    def __init__(self, bodies):
        self.messages = {f"r{i}": body for i, body in enumerate(bodies)}
        self.hidden = set()
        self.deleted, self.put_back = [], []

    def receive_message(self, QueueUrl, MaxNumberOfMessages, VisibilityTimeout, WaitTimeSeconds):
        batch = [
            {"ReceiptHandle": r, "Body": b}
            for r, b in self.messages.items()
            if r not in self.hidden
        ][:MaxNumberOfMessages]
        self.hidden |= {m["ReceiptHandle"] for m in batch}
        return {"Messages": batch} if batch else {}

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):
        assert VisibilityTimeout == 0
        self.put_back.append(ReceiptHandle)

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)
        del self.messages[ReceiptHandle]


class FakeS3:
    """Archive files of gzipped JSON lines, plus the live/ versions that exist."""

    def __init__(self, files: dict, live_versions=("v1",)):
        self.files = {
            key: gzip.compress("\n".join(json.dumps({"timestamp": t}) for t in times).encode())
            for key, times in files.items()
        }
        self.live_versions = live_versions

    def list_objects_v2(self, Bucket, Prefix, Delimiter=None, ContinuationToken=None):
        if Delimiter:
            return {"CommonPrefixes": [{"Prefix": f"{Prefix}{v}/"} for v in self.live_versions]}
        return {"Contents": [{"Key": k} for k in sorted(self.files) if k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        class Body:
            def __init__(self, data):
                self.data = data

            def read(self):
                return self.data

        return {"Body": Body(self.files[Key])}


class FakeSageMaker:
    def __init__(self, executing=False):
        self.executing = executing
        self.started = []

    def list_pipeline_executions(self, **kwargs):
        status = "Executing" if self.executing else "Succeeded"
        return {"PipelineExecutionSummaries": [{"PipelineExecutionStatus": status}]}

    def start_pipeline_execution(self, **kwargs):
        self.started.append(kwargs)
        return {"PipelineExecutionArn": "arn:aws:sagemaker:us-east-1:1:pipeline/x/execution/1"}


class FakeBuild:
    def __init__(self):
        self.calls = []

    def __call__(self, args, s3):
        self.calls.append(args)
        return {"first_timestamp": "2026-12-05T00:01:00+00:00", "rows_labelled": 100_000}


def archive(newest: str) -> dict:
    return {
        f"{SESSION}/hour=15/155900-c1.jsonl.gz": ["2026-12-06T11:00:00+00:00"],
        f"{SESSION}/hour=16/160000-c1.jsonl.gz": [SEEN, "2026-12-06T13:01:00+00:00"],
        f"{SESSION}/hour=16/160100-c1.jsonl.gz": ["2026-12-06T13:03:00+00:00"],
        f"{SESSION}/hour=19/195900-c1.jsonl.gz": ["2026-12-10T08:00:00+00:00", newest],
    }


def check(sqs, s3, sagemaker, build, dry_run=False):
    return run(
        sqs,
        s3,
        sagemaker,
        build,
        "https://sqs/queue",
        "fs-scored",
        "fs-datasets",
        "s3://fs-datasets/transactions/v2",
        dry_run=dry_run,
    )


# --- one pass ------------------------------------------------------------------------
def test_no_request_does_nothing():
    sagemaker, build = FakeSageMaker(), FakeBuild()
    result = check(FakeSQS([]), FakeS3({}), sagemaker, build)
    assert result["action"] == "none"
    assert not build.calls and not sagemaker.started


def test_not_ready_waits_and_keeps_the_request():
    sqs, sagemaker, build = FakeSQS([alarm_event()]), FakeSageMaker(), FakeBuild()
    result = check(sqs, FakeS3(archive("2026-12-12T00:00:00+00:00")), sagemaker, build)
    assert result["action"] == "wait"
    assert result["drift_seen_from"] == SEEN
    assert sqs.put_back == ["r0"] and not sqs.deleted
    assert not build.calls and not sagemaker.started


def test_busy_pipeline_waits():
    sqs, sagemaker, build = FakeSQS([alarm_event()]), FakeSageMaker(executing=True), FakeBuild()
    result = check(sqs, FakeS3(archive("2026-12-14T02:00:00+00:00")), sagemaker, build)
    assert result["action"] == "wait" and "already going" in result["reason"]
    assert sqs.put_back == ["r0"] and not build.calls and not sagemaker.started


def test_ready_builds_starts_once_and_closes_every_request():
    # Two requests in one episode (the alarm cleared and rang again): one retrain.
    sqs = FakeSQS([alarm_event("2026-12-05T18:07:00Z"), alarm_event()])
    sagemaker, build = FakeSageMaker(), FakeBuild()
    result = check(sqs, FakeS3(archive("2026-12-14T02:00:00+00:00")), sagemaker, build)

    assert result["action"] == "started"
    assert result["replay_detected"] is False
    assert result["drift_window"] == "2026-12-05 16:00"  # from the EARLIER alarm
    (args,) = build.calls
    assert (args.date, args.version, args.cutoff) == (
        "2026-12-05",
        "v2",  # live/v1 already exists
        "2026-12-14T02:00:00+00:00",
    )
    assert not args.dry_run
    (start,) = sagemaker.started
    params = {p["Name"]: p["Value"] for p in start["PipelineParameters"]}
    assert params == {
        "DatasetPrefix": "live",
        "DatasetVersion": "v2",
        "TrainDays": "2",
        "ValidDays": "1",
        "SkipDays": "2",  # 5 and 6 Dec come before the first whole post-drift day
    }
    assert sorted(sqs.deleted) == ["r0", "r1"] and not sqs.put_back


def test_a_replay_does_not_move_the_cutoff_backwards(caplog):
    # The simulator restarted at 20:00 and is replaying the day from simulated
    # midnight: the NEWEST file holds early times. The session still reached
    # 14 Dec 02:00, so the retrain is ready - and the replay is reported.
    files = archive("2026-12-14T02:00:00+00:00")
    files[f"{SESSION}/hour=20/200500-c1.jsonl.gz"] = [
        "2026-12-05T00:00:16+00:00",
        "2026-12-05T01:30:00+00:00",
    ]
    sqs, sagemaker, build = FakeSQS([alarm_event()]), FakeSageMaker(), FakeBuild()
    with caplog.at_level("WARNING", logger="fraudstream.retrain"):
        result = check(sqs, FakeS3(files), sagemaker, build)

    assert result["action"] == "started"
    assert result["cutoff"] == "2026-12-14T02:00:00+00:00"  # not 5 Dec 01:30
    assert result["replay_detected"] is True
    assert build.calls[0].cutoff == "2026-12-14T02:00:00+00:00"
    assert "clock went backwards" in caplog.text


def test_dry_run_starts_nothing_and_keeps_the_request():
    sqs, sagemaker, build = FakeSQS([alarm_event()]), FakeSageMaker(), FakeBuild()
    result = check(sqs, FakeS3(archive("2026-12-14T02:00:00+00:00")), sagemaker, build, True)
    assert result["action"] == "dry-run" and result["skip_days"] == 2
    assert build.calls[0].dry_run is True
    assert not sagemaker.started and sqs.put_back == ["r0"] and not sqs.deleted


def test_a_message_that_isnt_a_drift_alarm_is_dropped():
    sqs = FakeSQS(["not json", alarm_event(state="OK")])
    result = check(sqs, FakeS3({}), FakeSageMaker(), FakeBuild())
    assert result["action"] == "none"
    assert sorted(sqs.deleted) == ["r0", "r1"]
