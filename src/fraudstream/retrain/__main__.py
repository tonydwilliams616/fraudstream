"""python -m fraudstream.retrain check - the retrain check's command line.

What: one pass of trigger.run(): read open retrain requests, and once enough
      post-drift days have matured, build live/vN and start the training
      pipeline on it. Prints one JSON line saying what it did (none, wait,
      dry-run or started) and why. 35-apps runs it every 15 minutes as an ECS
      task (EventBridge Scheduler), with the pipeline image.
Settings (environment, set by 35-apps; flags override):
  RETRAIN_QUEUE_URL   the retrain-request queue (SQS)
  SCORED_BUCKET       the scored archive and the chargeback feed
  DATASETS_BUCKET     where live/vN is published
  REFERENCE_DATASET   the dataset version whose cards and shops the apps used
  TRAIN_DAYS, VALID_DAYS   the split of the post-drift days (default 2 and 1)
Usage:
  python -m fraudstream.retrain check [--dry-run]
  --dry-run reads the queue and the archive and builds nothing, starts nothing,
  and leaves the requests on the queue. Exit code 0 unless something failed.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from fraudstream.retrain import plan
from fraudstream.retrain.trigger import run


def main(argv: list[str] | None = None, clients: dict | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fraudstream.retrain")
    commands = parser.add_subparsers(dest="command", required=True)
    c = commands.add_parser("check", help="start a retrain once post-drift labels have matured")
    c.add_argument("--queue-url", default=os.environ.get("RETRAIN_QUEUE_URL"))
    c.add_argument("--scored-bucket", default=os.environ.get("SCORED_BUCKET"))
    c.add_argument("--datasets-bucket", default=os.environ.get("DATASETS_BUCKET"))
    c.add_argument("--reference", default=os.environ.get("REFERENCE_DATASET"))
    c.add_argument(
        "--train-days", type=int, default=int(os.environ.get("TRAIN_DAYS", plan.TRAIN_DAYS))
    )
    c.add_argument(
        "--valid-days", type=int, default=int(os.environ.get("VALID_DAYS", plan.VALID_DAYS))
    )
    c.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    missing = [
        name
        for name in ("queue_url", "scored_bucket", "datasets_bucket", "reference")
        if not getattr(args, name)
    ]
    if missing:
        parser.error(f"missing settings: {', '.join(missing)}")

    if clients is None:
        import boto3

        clients = {name: boto3.client(name) for name in ("sqs", "s3", "sagemaker")}
    from fraudstream.feedback.__main__ import build  # needs pyarrow: imported only when run

    result = run(
        clients["sqs"],
        clients["s3"],
        clients["sagemaker"],
        build,
        args.queue_url,
        args.scored_bucket,
        args.datasets_bucket,
        args.reference,
        args.train_days,
        args.valid_days,
        args.dry_run,
    )
    print(json.dumps(result, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
