"""python -m fraudstream.explain - reason codes and importance for a batch of transactions.

What: explains either the test days of a local dataset version or some hours
      of the scored archive in S3, and writes alerts.jsonl, importance.md and
      summary.json to --out.
Why:  offline, from files that outlive every teardown (model files, datasets,
      the archive bucket), so explanations cost nothing and never touch the
      live scoring path.
Examples:
  python -m fraudstream.explain --model models/<run>/model.json \
      --dataset data/transactions/v1 --out reports/shap/v1
  python -m fraudstream.explain --model s3://<artefacts bucket>/<key>/model.tar.gz \
      --archive-bucket <scored bucket> --from 2026-12-16T12 --to 2026-12-16T13 \
      --model-version 9 --out reports/shap/live-v9
  Add --rescore --threshold T to ask "what would THIS model have decided on
  those archived features?" - e.g. the retrained model on the drifted traffic
  the old model scored. The archived scores and alerts are set aside, so the
  score check doesn't apply: the alerts are this model's own.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from fraudstream.explain.run import (
    explain,
    from_archive,
    from_dataset,
    gain_by_reason,
    load_model,
    run_metrics,
    write_report,
)

log = logging.getLogger("fraudstream.explain")


def parse(argv: list[str]) -> argparse.Namespace:
    from fraudstream.simulator.replay import utc_hour

    p = argparse.ArgumentParser(prog="python -m fraudstream.explain")
    p.add_argument("--model", required=True, help="model.json or model.tar.gz, local or s3://")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset", type=Path, help="local dataset version folder")
    source.add_argument("--archive-bucket", help="scored archive bucket")
    p.add_argument("--from", dest="start", type=utc_hour, help="archive: first hour, YYYY-MM-DDTHH")
    p.add_argument("--to", dest="end", type=utc_hour, help="archive: end hour (exclusive)")
    p.add_argument("--model-version", type=int, help="archive: only records scored by this version")
    p.add_argument(
        "--threshold", type=float, help="alert threshold (dataset default: metrics.json)"
    )
    p.add_argument(
        "--rescore",
        action="store_true",
        help="archive: ignore the archived decisions; score with --model at --threshold",
    )
    p.add_argument("--top-k", type=int, default=3, help="reasons per alert, default 3")
    p.add_argument("--out", type=Path, required=True, help="report folder")
    args = p.parse_args(argv)
    if args.archive_bucket and not (args.start and args.end):
        p.error("--archive-bucket needs --from and --to")
    if args.rescore and not (args.archive_bucket and args.threshold is not None):
        p.error("--rescore is for --archive-bucket and needs --threshold")
    return args


def main(argv: list[str], env=os.environ, s3=None) -> int:
    args = parse(argv)
    metrics = run_metrics(args.model)
    if args.archive_bucket and s3 is None:
        import boto3

        s3 = boto3.client("s3", region_name=env.get("AWS_REGION", "us-east-1"))
    booster = load_model(args.model, s3=s3)

    if args.dataset:
        table = from_dataset(args.dataset)
        threshold = args.threshold
        if threshold is None and metrics:
            threshold = metrics["evaluation"]["alert_budget"]["threshold"]
        source = {"dataset": str(args.dataset), "part": "test days", "threshold": threshold}
    else:
        from fraudstream.simulator.replay import hour_prefixes

        prefixes = hour_prefixes(args.start, args.end)
        table = from_archive(s3, args.archive_bucket, prefixes, args.model_version)
        threshold = None
        if args.rescore:  # this model's own decisions, not the archived ones
            table = table.drop(columns=["score", "alert"])
            threshold = args.threshold
        source = {
            "archive": args.archive_bucket,
            "from": prefixes[0],
            "to": prefixes[-1],
            "scored_by_version": args.model_version,
            "rescored_at": threshold,
        }
    source["model"] = args.model

    report = explain(booster, table, threshold, args.top_k, gain_by_reason(metrics))
    summary = write_report(report, args.out, source)
    log.info("%s", json.dumps(summary))
    log.info("report written to %s", args.out)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main(sys.argv[1:]))
