"""fraudstream.simulator.replay - plays archived transactions back into Kafka (DR, Phase 7).

What: reads the scored archive for a window of scoring hours
      (s3://<scored bucket>/scored/dt=<date>/hour=<hh>/...), keeps each
      transaction once, puts them in event-time order, rebuilds the exact
      message the simulator originally sent (raw fields only - no features,
      score or label) and produces it to the transactions topic, keyed by
      card_id, at a steady rate.
Why:  in a regional disaster MSK is lost with its region; the archive's copy
      in the DR region is what survives. Replaying it into the DR cluster
      proves the data made it across and that DR can score it - the DR
      consumer scores these transactions again with the DR model.
Concepts:
  - This is PRODUCER replay: the same transaction IDs land at NEW offsets in
    the DR cluster. Downstream already de-duplicates on transaction_id.
  - At-least-once archive: a consumer crash can archive a transaction twice,
    so the first copy wins (as in fraudstream.feedback).
  - Event-time order, key = card_id: each card's purchases reach the consumer
    in order on one partition, so its history features build correctly.
Run: inside the VPC (MSK isn't reachable from outside) as a one-off ECS task
      using the simulator image and task definition with the fs-replay task
      role - see scripts/dr/run_replay.sh. The image's entry point is
      `python -m fraudstream.simulator`, which hands `replay ...` to main() here.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta

from fraudstream.simulator.events import MESSAGE_FIELDS, MESSAGE_SCHEMA_VERSION, Pacer

log = logging.getLogger(__name__)

ARCHIVE_PREFIX = "scored"


def hour_prefixes(start: datetime, end: datetime, prefix: str = ARCHIVE_PREFIX) -> list[str]:
    """Archive folders for every scoring hour from start (inclusive) to end (exclusive)."""
    if end <= start:
        raise ValueError("--to must be after --from")
    hours, t = [], start.replace(minute=0, second=0, microsecond=0)
    while t < end:
        hours.append(f"{prefix}/dt={t:%Y-%m-%d}/hour={t:%H}/")
        t += timedelta(hours=1)
    return hours


def _keys(s3, bucket: str, prefix: str) -> list[str]:
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    return sorted(obj["Key"] for page in pages for obj in page.get("Contents", []))


def to_message(record: dict) -> dict:
    """The message the simulator originally sent, rebuilt from an archived record."""
    message = {"schema_version": MESSAGE_SCHEMA_VERSION}
    message.update({field: record.get(field) for field in MESSAGE_FIELDS})
    return message


def load(s3, bucket: str, prefixes: Iterable[str]) -> tuple[list[dict], dict]:
    """Every transaction in the window once, in event-time order, plus counts for the log."""
    seen: dict[str, dict] = {}
    files = records = 0
    for prefix in prefixes:
        for key in _keys(s3, bucket, prefix):
            files += 1
            body = gzip.decompress(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            for line in body.decode().splitlines():
                if not line.strip():
                    continue
                records += 1
                record = json.loads(line)
                seen.setdefault(record["transaction_id"], to_message(record))  # first copy wins
    messages = sorted(seen.values(), key=lambda m: (m["timestamp"], m["transaction_id"]))
    counts = {"files": files, "records": records, "duplicates": records - len(messages)}
    return messages, counts


def replay(messages: list[dict], sink, pacer, stop: Callable[[], bool] = lambda: False) -> int:
    """Send the messages in order at the pacer's rate. Returns how many were sent."""
    sent = 0
    for message in messages:
        if stop():
            break
        pacer.wait()
        sink.send(message)
        sent += 1
        if sent % 10_000 == 0:
            log.info("replayed %s of %s", sent, len(messages))
    sink.flush()
    return sent


def utc_hour(text: str) -> datetime:
    """YYYY-MM-DDTHH as a UTC time (the archive's folders are in UTC)."""
    return datetime.strptime(text, "%Y-%m-%dT%H").replace(tzinfo=UTC)


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m fraudstream.simulator replay")
    p.add_argument(
        "--from",
        dest="start",
        type=utc_hour,
        required=True,
        help="first scoring hour, YYYY-MM-DDTHH (UTC)",
    )
    p.add_argument(
        "--to",
        dest="end",
        type=utc_hour,
        required=True,
        help="end hour, exclusive, YYYY-MM-DDTHH (UTC)",
    )
    p.add_argument(
        "--bucket", required=True, help="scored archive bucket (the DR replica in a drill)"
    )
    p.add_argument("--rate", type=float, default=100, help="messages per second, default 100")
    p.add_argument("--dry-run", action="store_true", help="load and count only - send nothing")
    return p.parse_args(argv)


def main(argv: list[str], env=os.environ, s3=None, sink=None, pacer=None) -> int:
    args = parse(argv)
    region = env.get("AWS_REGION", "us-east-1")
    if s3 is None:
        import boto3

        s3 = boto3.client("s3", region_name=region)

    prefixes = hour_prefixes(args.start, args.end)
    messages, counts = load(s3, args.bucket, prefixes)
    first = messages[0]["timestamp"] if messages else "-"
    last = messages[-1]["timestamp"] if messages else "-"
    log.info(
        "s3://%s %s..%s: %s files, %s records, %s duplicates dropped, %s to replay (event time %s .. %s)",
        args.bucket, prefixes[0], prefixes[-1], counts["files"], counts["records"],
        counts["duplicates"], len(messages), first, last,
    )  # fmt: skip
    if args.dry_run or not messages:
        return 0

    if sink is None:
        from fraudstream.simulator.kafka import KafkaSink, ensure_topic, producer_config

        bootstrap = env.get("BOOTSTRAP_SERVERS", "")
        if not bootstrap:
            raise SystemExit("BOOTSTRAP_SERVERS is required")
        topic = env.get("TOPIC", "transactions")
        config = producer_config(bootstrap, region, "fs-replay")
        ensure_topic(config, topic)
        sink = KafkaSink(config, topic)
    sent = replay(messages, sink, pacer or Pacer(args.rate))
    log.info("replay done: sent %s, delivered %s, failed %s", sent, sink.delivered, sink.failed)
    return 1 if sink.failed else 0
